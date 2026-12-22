"""``enqueue``, a única porta da fila: quem toca já ou escolhe o lugar, o teto, a rádio que começou no meio e o bot trazido para a call.
As mesmas regras valem por cada porta das pessoas (``/play``, botões do embed, canal da Jukebox e ``/readd``)."""

import asyncio
from contextlib import suppress
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import disnake
import pytest
from disnake.ext import commands

from empiremuse.cogs.music import Music
from empiremuse.music_cog import controller_embed, jukebox_steps, radio_guard
from empiremuse.music_cog.jukebox_state import JukeboxParseState
from empiremuse.music_cog.play_state import PlayState
from empiremuse.music_cog.radio_guard import RadioPass
from empiremuse.player import bring
from empiremuse.player.queue_rules import MAX_QUEUE_TECHNICAL, arrange
from empiremuse.player.results import Actor, Done
from empiremuse.rules.radio_mode import Decision
from empiremuse.player.track_queue import TrackQueue
from empiremuse.utils.music.errors import DiffVoiceChannel, GenericError, NoVoice
from empiremuse.utils.music.models import playback_steps
from empiremuse.utils.others import PlayerControls
from empiremuse.utils.radio.jukebox_radio import Refused as RadioRefused
from tests.player.test_player_queue_ops import ME, NOT_DJ, OTHER, queue_of, queue_world
from tests.player.test_player_races import started
from tests.player.test_player_service import kind
from tests.support.player_world import Player, World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

ROLES = ["real_dj", "named", "requester", "creator", "self_promoted", "nobody"]
REAL = ("real_dj", "named")


def new(*uids):
    return [song(uid, 1) for uid in uids or ("x",)]


def queued(world, uid):
    return next(track for track in world.player.queue if track.unique_id == uid)


# ---------------------------------------------------------------------- quem escolhe o lugar


@pytest.mark.parametrize("restricted", [False, True], ids=["free", "restricted"])
@pytest.mark.parametrize("who", ROLES)
@pytest.mark.parametrize(
    ("place", "placed", "queue", "playing"),
    [
        ({"now": True}, "now", "abcd", "x"),
        ({"position": 2}, "position", "axbcd", "atual"),
        ({}, "queue", "abcdx", "atual"),
    ],
    ids=["now", "position", "end"],
)
async def test_only_a_real_dj_plays_now_or_picks_the_place(place, placed, queue, playing, who, restricted):
    world = queue_world(who, restrict_mode=restricted)
    before = set(world.player.dj)
    result = await world.do.enqueue(ME, new(), **place)
    if restricted and who in ("requester", "nobody"):  # quem já é DJ da sessão continua pedindo, no fim da fila
        assert kind(result) == "refused:forbidden:restricted" and queue_of(world) == "abcd"
        return
    if who not in REAL:
        placed, queue, playing = "queue", "abcdx", "atual"
    assert result.fields["placed"] == placed and queue_of(world) == queue
    assert world.player.current.unique_id == playing == result.track_id
    assert result.queue_version == world.player.queue.version and not world.player.votes.ballots
    assert world.player.dj == before | ({1} if who in ("nobody", "requester") else set())


@pytest.mark.parametrize("who", ["real_dj", "nobody"])
@pytest.mark.parametrize("place", [{"now": True}, {"position": 1}])
async def test_a_song_already_in_the_queue_moves_only_for_a_real_dj(place, who):
    world = queue_world(who)
    result = await world.do.enqueue(ME, [queued(world, "c")], **place)
    if who == "real_dj":
        assert result.fields["added"] == 1
        assert world.player.current.unique_id + queue_of(world) == ("cabd" if place.get("now") else "atualcabd")
    else:
        assert result.fields == {"placed": "queue", "added": 0, "skipped": 0, "tracks": []}
        assert queue_of(world) == "abcd" and world.player.dj == set() and world.player.done == []


@pytest.mark.parametrize("restricted", [False, True], ids=["free", "restricted"])
@pytest.mark.parametrize("who", ROLES)
async def test_replacing_the_queue_is_for_a_real_dj_and_keeps_the_current_song(who, restricted):
    world = queue_world(who, restrict_mode=restricted)
    result = await world.do.enqueue(ME, new("x", "y"), replace=True)
    if who not in REAL:
        assert kind(result) == NOT_DJ and queue_of(world) == "abcd"
        return
    assert queue_of(world) == "xy" and world.player.current.unique_id == "atual" and world.player.done == []
    undone = await world.do.queue_undo(ME, result.fields["undo"]["id"])
    assert isinstance(undone, Done) and queue_of(world) == "abcd"


async def test_replacing_a_queue_that_changed_does_nothing():
    world = queue_world()
    assert kind(await world.do.enqueue(ME, new(), replace=True, expected_queue="1.99")) == "refused:queue_changed"
    assert queue_of(world) == "abcd"


@pytest.mark.parametrize("place", [{"now": True}, {"replace": True}])
async def test_a_loading_player_refuses_what_changes_the_queue_of_others(place):
    world = queue_world(locked=True)
    assert kind(await world.do.enqueue(ME, new(), **place)) == "refused:busy:loading" and queue_of(world) == "abcd"
    assert isinstance(await world.do.enqueue(ME, new()), Done)


async def test_playing_now_ends_the_repeat_of_the_current_song():
    world = queue_world(loop="current")
    world.player.current.info["extra"]["track_loops"] = 3
    old = world.player.current
    assert isinstance(await world.do.enqueue(ME, new(), now=True), Done)
    assert world.player.loop is False and old.info["extra"]["track_loops"] == 0
    assert world.player.done == ["track_end", "next"]


async def test_a_song_asked_again_leaves_the_history():
    world = queue_world("nobody")
    old, failed = song("p", 2), song("f", 2)
    world.player.played.append(old)
    world.player.failed_tracks.append(failed)
    assert isinstance(await world.do.enqueue(ME, [failed, old]), Done)
    assert queue_of(world) == "abcdfp" and not world.player.played and not world.player.failed_tracks


async def test_an_answer_that_fails_does_not_leave_the_song_waiting_and_keeps_the_promotion():
    world = World(people=2, current=None)
    with pytest.raises(ConnectionError):
        await world.do.enqueue(ME, new(), announce=AsyncMock(side_effect=ConnectionError))
    assert world.player.current.unique_id == "x" and world.player.dj == {1}


async def test_playing_now_waits_for_the_stage_lock(monkeypatch):
    world = queue_world()
    started(world, monkeypatch, 60, stage_title_event=True)  # no palco a trava é de 120 s
    assert kind(await world.do.enqueue(ME, new(), now=True)) == "refused:stage_locked"
    assert queue_of(world) == "abcd" and world.player.done == []
    assert isinstance(await world.do.enqueue(ME, new()), Done)  # no fim da fila não há o que esperar


# ---------------------------------------------------------------------- o que mudou durante a resposta


def song_ended(world):
    world.player.current = world.player.last_track = world.player.queue.popleft()


def song_ending(world):
    world.player.locked = True  # a próxima já vai tocar, e a que termina ainda aparece


def between_songs(world):
    world.player.current = None


@pytest.mark.regression
@pytest.mark.parametrize(
    ("change", "playing", "queue", "done"),
    [
        (song_ended, "x", "abcd", []),
        (song_ending, "atual", "xabcd", []),
        (between_songs, "x", "abcd", ["next"]),
        (lambda world: world.leave(1), "atual", "xabcd", []),
    ],
    ids=["song_ended", "song_ending", "between_songs", "person_left"],
)
async def test_playing_now_checks_the_song_and_the_person_again_after_the_answer(change, playing, queue, done):
    """A música pedida nunca é pulada, e a atual só termina se ainda é a mesma e quem pediu ainda está na call."""
    world = queue_world()
    result = await world.do.enqueue(ME, new(), now=True, announce=AsyncMock(side_effect=lambda *_: change(world)))
    assert isinstance(result, Done) and result.track_id == playing
    assert (world.player.current.unique_id, queue_of(world), world.player.done) == (playing, queue, done)


@pytest.mark.regression
@pytest.mark.parametrize("operation", ["enqueue", "skip", "back"])
async def test_a_radio_that_starts_while_the_song_ends_goes_on(operation):
    world = queue_world()
    player = world.player
    player.played.append(song("antes", 2))

    async def track_end(ignore_track_loop=False):
        player.radio_mode, player.radio_epoch = object(), player.radio_epoch + 1

    player.track_end = track_end
    await (world.do.enqueue(ME, new(), now=True) if operation == "enqueue" else getattr(world.do, operation)(ME))
    assert player.radio_mode is not None and player.done == []


# ---------------------------------------------------------------------- o teto da fila


@pytest.mark.parametrize(
    ("index", "limit", "may_move", "queue", "entered"),
    [
        (None, 9, False, "abcxy", "xy"),
        (0, 9, True, "bxyac", "bxy"),
        (1, 9, True, "abxyc", "bxy"),
        (99, 9, True, "acbxy", "bxy"),
        (None, 4, False, "abcx", "x"),
        (0, 4, True, "bxac", "bx"),
        (None, 3, False, "abc", ""),
    ],
)
async def test_where_songs_enter_and_how_many_fit(index, limit, may_move, queue, entered):
    a, b, c, x, y = (song(uid) for uid in "abcxy")
    result, chosen = arrange([a, b, c], [b, x, y], index, limit, may_move=may_move)
    assert ("".join(t.unique_id for t in result), "".join(t.unique_id for t in chosen)) == (queue, entered)


@pytest.mark.regression
async def test_a_song_already_in_the_queue_takes_no_room_from_the_ceiling():
    """``/readd`` de um DJ perto do teto, com uma música do histórico que já está na fila."""
    a, b, x, y = (song(uid) for uid in "abxy")
    result, chosen = arrange([a, b], [x, y, a], None, 3, may_move=True)
    assert [t.unique_id for t in result] == ["b", "x", "a"] and chosen == [x, a]


@pytest.mark.parametrize(
    ("option", "owner", "limit"),
    [(0, False, 2000), (5, False, 5), (9999, False, 2000), (5, True, 2000), (0, True, 2000)],
)
async def test_a_list_enters_up_to_the_ceiling_and_says_what_stayed_out(option, owner, limit):
    world = World(people=2, queue=[song(f"q{n}", 2) for n in range(limit - 1)])
    world.bot.config["QUEUE_MAX_ENTRIES"] = option
    world.bot.is_owner.return_value = owner
    result = await world.do.enqueue(ME, new("x", "y", "z"))
    assert (result.fields["added"], result.fields["skipped"]) == (1, 2) and len(world.player.queue) == limit
    world.now += 60
    full = await world.do.enqueue(ME, new("w"))
    assert kind(full) == "refused:queue_full" and full.fields["limit"] == limit and len(world.player.queue) == limit


# ---------------------------------------------------------------------- cada porta


def play(world, *, force="no", position=0):
    cog = world.cog(Music)
    cog._play_reply = AsyncMock()
    world.pool.erasure_tombstones = NS(now=lambda: 1.0)
    req = PlayState(
        inter=world.inter(1),
        query="x",
        position=position,
        force_play=force,
        mix=False,
        manual_selection=False,
        options=False,
        server=None,
        manual_bot_choice="no",
    )
    req.guild, req.bot, req.player, req.tracks = world.guild, world.bot, world.player, song("x")
    req.embed, req.embed_description, req.radio_pass = disnake.Embed(), "", RadioPass()
    return cog._play_enqueue(req)


@pytest.mark.regression
async def test_a_request_answers_for_the_player_that_received_it():
    """O player de quando o ``/play`` começou saiu durante a busca da capa, e outro já está no lugar dele."""
    world = World(people=2)
    old, cog = world.player, world.cog(Music)

    async def artwork(req):
        world.without_player()
        world.player = world.bot.music.players[1] = Player(world, None, [], channel_id=None, player_creator=1)

    req = PlayState(
        inter=world.inter(1),
        query="x",
        position=0,
        force_play="no",
        mix=False,
        manual_selection=False,
        options=False,
        server=None,
        manual_bot_choice="no",
    )
    req.guild, req.bot, req.player, req.tracks = world.guild, world.bot, old, NS(tracks=new())
    req.embed, req.embed_description, req.log_text, connected = disnake.Embed(), "", "", []
    req.radio_pass = RadioPass()
    world.pool.erasure_tombstones, cog._play_playlist_artwork = NS(now=lambda: 1.0), artwork
    cog._play_embed, cog._play_reply, cog.log_request = Mock(), AsyncMock(), Mock()
    cog._play_connect = AsyncMock(side_effect=lambda req: connected.append(req.player))
    await cog._play_enqueue(req)
    assert world.player is not old and connected == [world.player]
    assert cog.log_request.call_args.args[0] is world.player


async def embed(world, control):
    cog, inter = world.cog(Music), world.inter(1)
    cog.check_player_queue = AsyncMock()
    cog.get_tracks = AsyncMock(return_value=([song("x")], None))
    world.pool.enqueue_track_embed_cooldown = NS(get_bucket=lambda _: NS(update_rate_limit=lambda: None))
    req = NS(author=inter.author, bot=world.bot, channel=NS(guild=world.guild), control=control, interaction=inter)
    req.node, req.player, req.url, req.vc_id = None, world.player, "https://example.com/x", 50
    req.track, req.seek_status = [], False
    await controller_embed._pc_embed_track(cog, req)


def typed(world):
    message = NS(id=77, guild=world.guild, channel=NS(), author=world.people[1])
    req = NS(message=message, player=world.player, tracks=new(), attachment=None, radio_pass=RadioPass(), response=None)
    req.components, req.embed, req.destroy_message, req.cleanup = [], None, False, False
    return jukebox_steps._pr_enqueue(world.cog(Music), req)


def readd(world):
    world.player.played.append(song("x"))
    return Music.readd_songs.callback(world.cog(Music), world.inter(1))


# porta: (o pedido da música ``x`` pela pessoa 1, o que ela pediu)
DOORS = {
    "play": (play, "end"),
    "play_now": (lambda w: play(w, force="yes"), "now"),
    "play_position": (lambda w: play(w, position=1), "next"),
    "embed_now": (lambda w: embed(w, PlayerControls.embed_forceplay), "now"),
    "embed_add": (lambda w: embed(w, PlayerControls.embed_enqueue_track), "end"),
    "jukebox_channel": (typed, "end"),
    "readd": (readd, "end"),
}
PLACES = {"end": ("atual", "abcdx"), "now": ("x", "abcd"), "next": ("atual", "xabcd")}


@pytest.mark.parametrize("who", ["real_dj", "requester", "nobody"])
@pytest.mark.parametrize("door", list(DOORS))
async def test_every_door_puts_the_song_where_the_person_may(door, who):
    ask, wanted = DOORS[door]
    world = queue_world(who)
    await ask(world)
    expected = PLACES[wanted if who == "real_dj" else "end"]
    assert (world.player.current.unique_id, queue_of(world)) == expected


@pytest.mark.parametrize("door", list(DOORS))
async def test_every_door_refuses_the_song_after_the_technical_ceiling(door):
    world = queue_world()
    world.player.queue.extend(song(f"q{n}", 2) for n in range(MAX_QUEUE_TECHNICAL - 4))
    with pytest.raises(GenericError) as error:
        await DOORS[door][0](world)
    assert "2000" in error.value.text and len(world.player.queue) == 2000 and world.player.done == []


@pytest.mark.parametrize("door", list(DOORS))
async def test_every_door_refuses_a_restricted_player(door):
    world = queue_world("nobody", restrict_mode=True)
    with pytest.raises(GenericError):
        await DOORS[door][0](world)
    assert queue_of(world) == "abcd"


async def embed_button(world, control, uid, clicked=None):
    """O botão do embed da música ``uid``, com a procura e a checagem da fila de verdade; ``clicked``: o bot que recebeu o clique."""
    cog, inter = world.cog(Music), world.inter(1, music_bot=None, bot=clicked or world.bot)
    cog.bot.config, cog.log_request = world.bot.config, lambda *args, **kwargs: None
    req = NS(author=inter.author, bot=world.bot, channel=NS(guild=world.guild), control=control, interaction=inter)
    req.node, req.player, req.url, req.vc_id = None, world.player, f"https://example.com/{uid}", 50
    await controller_embed._pc_embed_find_track(cog, req)
    await controller_embed._pc_embed_track(cog, req)


@pytest.mark.regression
async def test_playing_now_a_song_of_a_full_queue_is_not_refused_by_the_ceiling():
    """Tocar agora o que já está na fila não a aumenta; adicionar segue a recusa cedo."""
    world = queue_world()
    world.bot.config["QUEUE_MAX_ENTRIES"] = 4
    with pytest.raises(GenericError):
        await embed_button(world, PlayerControls.embed_enqueue_track, "b")
    await embed_button(world, PlayerControls.embed_forceplay, "b")
    assert world.player.current.unique_id == "b" and queue_of(world) == "acd"


@pytest.mark.regression
async def test_a_song_of_the_history_asked_by_the_embed_belongs_to_who_clicked():
    world = queue_world()
    old = song("velha", 2)
    old.info["extra"]["requester"] = 2
    world.player.played.append(old)
    await embed_button(world, PlayerControls.embed_enqueue_track, "velha")
    asked = world.player.queue[-1]
    assert (asked.unique_id, asked.info["extra"]["requester"]) == ("velha", 1) and not world.player.played
    assert old.info["extra"]["requester"] == 2


@pytest.mark.regression
async def test_the_embed_restarts_the_song_of_the_bot_that_plays_it(monkeypatch):
    """O clique pode chegar a outro bot do pool que não o que toca."""
    monkeypatch.setattr(controller_embed, "asyncio", NS(sleep=AsyncMock()))
    world = queue_world()
    await embed_button(world, PlayerControls.embed_forceplay, "atual", clicked=NS(user=NS(id=901)))
    assert ("seek", 0) in world.player.done and queue_of(world) == "abcd"


@pytest.mark.regression
@pytest.mark.parametrize("command", [Music.readd_songs, Music.readd_legacy], ids=["slash", "prefix"])
async def test_readd_waits_only_for_the_interval_of_who_asks(command):
    """O intervalo dela é o do ``enqueue``, por pessoa; o do servidor fazia uma pessoa esperar pelas outras."""
    assert not command._buckets.valid


# ---------------------------------------------------------------------- rádio ao vivo


async def test_a_radio_that_started_after_the_request_drops_it():
    world = queue_world(radio_epoch=2)
    assert kind(await world.do.enqueue(ME, new(), radio_epoch=1)) == "refused:radio_active:discarded"
    assert queue_of(world) == "abcd"


@pytest.mark.parametrize("answer", ["leaves", "vote", "unconfirmed"])
async def test_over_a_live_radio_the_request_waits_for_the_confirmation(answer):
    world = World(people=3, current=None, radio_mode=object())

    async def leave(member, player, *, still_valid):
        assert member.id == 1 and still_valid()
        if answer == "vote":
            raise RadioRefused("jukebox.radio.vote.opened")
        player.radio_mode, player.radio_epoch = None, 1

    world.pool.radio.jukebox = NS(
        leave_for_music=AsyncMock(side_effect=leave), vote_view=lambda _: NS(votes=1, needed=2)
    )
    result = await world.do.enqueue(ME, new(), leave_radio=answer != "unconfirmed")
    if answer == "leaves":
        assert isinstance(result, Done) and world.player.current.unique_id == "x"
    else:
        expected = "radio_active:vote_opened" if answer == "vote" else "radio_confirm_required"
        assert kind(result) == f"refused:{expected}" and world.player.done == [] and not world.player.queue


@pytest.mark.regression
@pytest.mark.parametrize("door", ["enqueue", "back"])
async def test_the_confirmation_to_leave_a_radio_is_only_for_the_player_that_asked(door):
    def in_radio(epoch):
        world = World(people=3, current=None, radio_mode=object(), dj_role={1})
        world.player.queue, world.stopped = TrackQueue(epoch=epoch), []
        world.player.played.append(song("antes"))

        async def leave(*args, **_):
            world.stopped.append(door)
            world.player.radio_mode = None

        world.pool.radio.jukebox = NS(leave_for_music=leave, leave_for_back=leave)
        return world

    async def ask(world, **confirmed):
        return await (world.do.enqueue(ME, new(), **confirmed) if door == "enqueue" else world.do.back(ME, **confirmed))

    here, there = in_radio(1), in_radio(2)
    asked = await ask(here)
    confirmed = {"leave_radio": True, "expected_queue": asked.fields["queue_version"]}
    assert kind(asked) == "refused:radio_confirm_required"
    assert kind(await ask(there, **confirmed)) == "refused:queue_changed" and there.stopped == []
    assert kind(await ask(here, **confirmed)) == "done" and here.stopped == [door]
    assert kind(await ask(there, leave_radio=True)) == "done"  # quem não manda a versão segue como antes


@pytest.mark.regression
async def test_who_leaves_the_call_while_the_radio_stops_puts_no_song(monkeypatch):
    world, idle = World(people=3, current=None, radio_mode=object()), AsyncMock()
    monkeypatch.setattr(playback_steps, "go_idle", idle)

    async def leave(member, player, *, still_valid):
        player.radio_mode, player.radio_epoch = None, 1
        world.leave(1)

    world.pool.radio.jukebox = NS(leave_for_music=leave)
    result = await world.do.enqueue(ME, new(), leave_radio=True)
    assert kind(result) == "refused:other_call" and not world.player.queue and world.player.done == []
    idle.assert_awaited_once_with(world.player)  # a rádio já parou: o tempo ocioso começa


def confirmed_radio(world, monkeypatch):
    """A rádio toca e quem pede confirma que ela pare; ``left`` conta as vezes em que ela parou."""
    left, player = [], world.player

    async def leave(member, _, *, still_valid):
        if not still_valid():
            return
        left.append(member.id)
        player.radio_mode, player.radio_epoch = None, player.radio_epoch + 1

    player.radio_mode = object()
    world.pool.radio.jukebox = NS(leave_preview=AsyncMock(return_value=Decision.DIRECT), leave_for_music=leave)
    monkeypatch.setattr(radio_guard, "_ask", AsyncMock(return_value=NS(author=world.people[1])))
    monkeypatch.setattr(radio_guard, "_close", AsyncMock())
    return left


async def play_over_radio(world):
    """O ``/play`` inteiro depois da busca: a porta da rádio e a fila."""
    cog, inter = world.cog(Music), world.inter(1)
    cog._play_reply = AsyncMock()
    world.pool.erasure_tombstones = NS(now=lambda: 1.0)
    req = PlayState(
        inter=inter,
        query="x",
        position=0,
        force_play="no",
        mix=False,
        manual_selection=False,
        options=False,
        server=None,
        manual_bot_choice="no",
    )
    req.guild, req.bot, req.player, req.tracks = world.guild, world.bot, world.player, song("x")
    req.author, req.voice_channel, req.guild_data = inter.author, world.channel, world.bot.get_data.return_value
    req.embed, req.embed_description = disnake.Embed(), ""
    if not await cog._play_ensure_player(req):
        await cog._play_enqueue(req)


async def typed_over_radio(world):
    message = NS(id=77, guild=world.guild, channel=NS(), author=world.people[1])
    req = JukeboxParseState(message=message, text_channel=None, data={}, response=None, attachment=None, source=None)
    req.player, req.tracks, req.components = world.player, new(), []
    cog = world.cog(Music)
    await jukebox_steps._pr_gate(cog, req, world.player)
    if not req.stopped:
        await jukebox_steps._pr_enqueue(cog, req)


ASKED_IN_RADIO = {
    "play": play_over_radio,
    "embed": lambda w: embed(w, PlayerControls.embed_enqueue_track),
    "jukebox_channel": typed_over_radio,
    "readd": readd,
}


def leaves_the_call(world):
    world.leave(1)


def asks_twice(world):
    world.service._in_flight.add((1, 1))


@pytest.mark.regression
@pytest.mark.parametrize("change", [leaves_the_call, asks_twice])
@pytest.mark.parametrize("door", list(ASKED_IN_RADIO))
async def test_the_radio_stops_only_for_a_song_that_enters(monkeypatch, door, change):
    """O que muda enquanto o passo de confirmação é redesenhado não deixa a call sem a rádio e sem a música."""
    world = World(people=3, current=None)
    left = confirmed_radio(world, monkeypatch)
    monkeypatch.setattr(radio_guard, "_close", AsyncMock(side_effect=lambda *_, **__: change(world)))
    with suppress(Exception):
        await ASKED_IN_RADIO[door](world)
    assert left == [1] and world.player.current.unique_id == "x"


def another_radio(world):
    world.player.radio_epoch += 1


@pytest.mark.regression
@pytest.mark.parametrize("change", [leaves_the_call, asks_twice, another_radio])
@pytest.mark.parametrize("door", list(ASKED_IN_RADIO))
async def test_a_request_refused_after_the_click_leaves_the_radio_playing(monkeypatch, door, change):
    world = World(people=3, current=None)
    left, settings = confirmed_radio(world, monkeypatch), world.bot.get_data.return_value
    if change is asks_twice:
        change(world)
    else:
        answer = AsyncMock(return_value=settings, side_effect=lambda *_, **__: change(world) or settings)
        world.bot.get_data = answer  # muda enquanto o banco responde
    with pytest.raises((GenericError, DiffVoiceChannel, NoVoice, commands.MaxConcurrencyReached)):
        await ASKED_IN_RADIO[door](world)
    assert left == [] and world.player.radio_mode is not None and not world.player.queue


@pytest.mark.regression
async def test_the_confirmation_does_not_stop_the_radio_of_the_player_that_took_the_place(monkeypatch):
    """O ``radio_epoch`` conta as rádios de um player: o do novo pode ser igual ao do que perguntou."""
    world = World(people=3, current=None)
    left, asked = confirmed_radio(world, monkeypatch), world.player
    passed = await radio_guard.confirm_leave_radio(world.pool, world.bot, world.inter(1), asked)
    other = world.bot.music.players[1] = Player(world, None, [], radio_mode=object())
    with pytest.raises(GenericError) as error:
        await radio_guard.enqueue_songs(world.service, ME, world.inter(1), asked, passed, new(), announce=AsyncMock())
    assert error.value.text == asked.tr("jukebox.radio.discarded") and passed.epoch == other.radio_epoch
    assert left == [] and other.radio_mode is not None and not other.queue


@pytest.mark.regression
async def test_a_confirmed_request_goes_on_when_the_radio_ended_by_itself_after_the_click(monkeypatch):
    world = World(people=3, current=None)
    left, settings, reads = confirmed_radio(world, monkeypatch), world.bot.get_data.return_value, []

    async def ended(*_, **__):
        reads.append(1)
        if len(reads) == 2:  # a primeira leitura é a da porta, antes do clique
            world.player.radio_mode, world.player.radio_epoch = None, world.player.radio_epoch + 1
        return settings

    world.bot.get_data = ended
    await readd(world)
    assert left == [] and world.player.current.unique_id == "x"


@pytest.mark.regression
@pytest.mark.parametrize("door", list(ASKED_IN_RADIO))
async def test_a_request_refused_by_the_interval_leaves_the_radio_playing(monkeypatch, door):
    world = World(people=3, current=None)
    for uid in "abc":  # os 3 pedidos que cabem em 12 s
        await world.do.enqueue(ME, new(uid))
    left, before = confirmed_radio(world, monkeypatch), queue_of(world)
    with pytest.raises(commands.CommandOnCooldown):
        await ASKED_IN_RADIO[door](world)
    assert left == [] and world.player.radio_mode is not None and queue_of(world) == before


@pytest.mark.regression
@pytest.mark.parametrize("door", list(ASKED_IN_RADIO))
async def test_a_request_that_stops_the_radio_spends_the_interval_once(monkeypatch, door):
    world = World(people=3, current=None)
    for uid in "ab":
        await world.do.enqueue(ME, new(uid))
    left = confirmed_radio(world, monkeypatch)
    await ASKED_IN_RADIO[door](world)
    assert left == [1] and queue_of(world) == "bx"
    assert kind(await world.do.enqueue(ME, new("y"))).startswith("refused:cooldown")


@pytest.mark.regression
async def test_playing_now_in_a_locked_stage_leaves_the_radio_playing(monkeypatch):
    world = World(people=3, current=None, dj_role={1})
    left = confirmed_radio(world, monkeypatch)
    monkeypatch.setattr("empiremuse.utils.music.checks.voice_status_lock_remaining", lambda *_: 30)
    with pytest.raises(GenericError):
        await embed(world, PlayerControls.embed_forceplay)
    assert left == [] and world.player.radio_mode is not None and not world.player.queue


# ---------------------------------------------------------------------- sem player: traz o bot


@pytest.mark.parametrize("actor", [ME, Actor(1)], ids=["guild", "voice_only"])
async def test_a_request_without_a_player_brings_the_bot(actor):
    world = World(people=2)
    world.without_player()
    result = await world.do.enqueue(actor, new("x", "y"))
    assert isinstance(result, Done) and result.track_id == "x" and queue_of(world) == "y"
    assert world.player.done == [("connect", 50), "next"]
    assert world.player.text_channel is world.channel and world.player.player_creator == 1
    assert world.player.dj == set()  # quem trouxe o bot já é DJ da sessão


async def test_two_requests_at_once_bring_one_player():
    world = World(people=2)
    world.without_player()
    results = await asyncio.gather(world.do.enqueue(ME, new("x")), world.do.enqueue(OTHER, [song("y", 2)]))
    assert all(isinstance(result, Done) for result in results) and len(world.created) == 1
    assert world.player.current.unique_id == "x" and queue_of(world) == "y"
    assert not world.service._creating  # a vaga some com o último pedido


@pytest.mark.parametrize(
    ("seconds", "channel", "answer"),
    [(9, 50, "done"), (10, 50, "refused:no_player:reconnecting"), (9, 51, "refused:no_free_bot")],
)
async def test_a_player_out_of_the_call_takes_requests_only_while_it_is_joining(seconds, channel, answer):
    world = World(people=2)
    world.guild.me.voice, world.player.joined_at, world.player.channel_id = None, world.now, channel
    world.now += seconds
    assert kind(await world.do.enqueue(ME, new())) == answer
    assert queue_of(world) == ("x" if answer == "done" else "") and world.player.done == []


@pytest.mark.regression
@pytest.mark.parametrize(
    ("actor", "answer"), [(Actor(1, "command", 1, 900), "other_call"), (ME, "no_free_bot")], ids=["command", "panel"]
)
async def test_who_changed_call_during_the_search_is_told_so(actor, answer):
    world = World(people=2)
    world.leave(1)
    world.people[1].voice = NS(channel=NS(id=51))
    result = await world.do.enqueue(actor, new())
    assert kind(result) == f"refused:{answer}" and not world.player.queue


@pytest.mark.regression
async def test_a_player_stopped_during_the_answer_does_not_connect():
    world = World(people=2)
    world.without_player()

    async def announce(*_):
        await world.player.destroy()
        await world.player.closing

    assert kind(await world.do.enqueue(ME, new(), announce=announce)) == "refused:no_player"
    assert world.player.done == ["destroy"]


@pytest.mark.regression
async def test_after_a_connection_that_failed_the_next_request_connects_again():
    world = World(people=2)
    actor = await made_by_a_command(world)

    async def fails(player):
        player.channel_id = 50  # o player guarda a call antes de entrar
        raise ConnectionError

    with pytest.raises(ConnectionError):
        await world.do.enqueue(actor, new("x"), connect=fails)
    world.now += 60
    assert not world.player.queue  # a música do pedido que falhou não fica à espera do bot
    assert isinstance(await world.do.enqueue(ME, new("y")), Done)
    assert world.player.done == [("connect", 50), "next"] and world.player.current.unique_id == "y"


@pytest.mark.regression
async def test_a_bot_that_does_not_enter_takes_out_only_the_songs_of_that_request(monkeypatch):
    world = World(people=2, current=None, queue=[song("deles", 2)], dj_role={1})
    world.guild.me.voice = world.player.channel_id = None
    monkeypatch.setattr(Player, "connect", AsyncMock(side_effect=ConnectionError("detalhe")))
    asked = [
        await world.do.enqueue(ME, new("x")),
        await world.do.enqueue(ME, [*new("z"), song("deles", 2)], position=1),  # a dela, pedida de novo pelo DJ
        await world.do.enqueue(ME, new("y"), replace=True),
    ]
    assert [kind(result) for result in asked] == ["refused:bot_unavailable:join_failed"] * 3
    assert [track.unique_id for track in world.player.queue] == ["deles"] and world.player.queue_undo is None


@pytest.mark.regression
async def test_songs_of_the_history_go_back_to_it_when_the_bot_does_not_enter(monkeypatch):
    world = World(people=2, current=None, queue=[])
    world.guild.me.voice = world.player.channel_id = None
    played, failed = [song(uid, 2) for uid in "abc"], [song("d", 2), song("e", 1)]
    world.player.played.extend(played)
    world.player.failed_tracks.extend(failed)
    monkeypatch.setattr(Player, "connect", AsyncMock(side_effect=ConnectionError("detalhe")))
    asked = await world.do.enqueue(ME, [played[0], played[1], failed[0], *new("x")])
    assert kind(asked) == "refused:bot_unavailable:join_failed" and not world.player.queue
    assert (list(world.player.played), list(world.player.failed_tracks)) == (played, failed)


@pytest.mark.regression
@pytest.mark.parametrize(
    "change, left", [("clear", (None, "deles")), ("remove", (None, "delesb")), ("undo", ("deles", "b"))]
)
async def test_a_change_of_the_queue_while_the_bot_enters_stays(monkeypatch, change, left):
    world = World(people=2, current=None, queue=[song("deles", 2), song("b", 2)], dj_role={1, 2})
    world.guild.me.voice = world.player.channel_id = None

    async def appears_and_falls(*_, **__):
        world.guild.me.voice = NS(channel=world.channel)
        if change == "clear":
            changed = await world.do.queue_clear(OTHER, expected_queue=world.player.queue.version)
        elif change == "remove":  # outra pessoa tira uma das novas: a fila de antes da troca ainda volta
            changed = await world.do.queue_remove(OTHER, {"x"})
        else:
            changed = await world.do.queue_undo(ME, world.player.queue_undo.id)
        assert isinstance(changed, Done)
        world.guild.me.voice = None
        raise ConnectionError

    monkeypatch.setattr(Player, "connect", appears_and_falls)
    assert kind(await world.do.enqueue(ME, new("b", "x"), replace=True)) == "refused:bot_unavailable:join_failed"
    playing = getattr(world.player.current, "unique_id", None)
    assert (playing, "".join(track.unique_id for track in world.player.queue)) == left
    assert (world.player.queue_undo is not None) is (change != "undo")


@pytest.mark.regression
async def test_only_the_songs_still_in_the_queue_go_back_to_their_place_in_the_history(monkeypatch):
    world = World(people=2, current=None, queue=[])
    world.guild.me.voice = world.player.channel_id = None
    world.player.played.extend(played := [song(uid, 1) for uid in "abc"])

    async def appears_and_falls(*_, **__):
        world.guild.me.voice = NS(channel=world.channel)
        assert isinstance(await world.do.queue_remove(ME, ["a"]), Done)
        world.guild.me.voice = None
        raise ConnectionError

    monkeypatch.setattr(Player, "connect", appears_and_falls)
    assert kind(await world.do.enqueue(ME, played[:2])) == "refused:bot_unavailable:join_failed"
    assert list(world.player.played) == played[1:]


@pytest.mark.regression
@pytest.mark.parametrize("change", [None, "plays", "clear"])
async def test_a_request_that_left_something_behind_still_counts_as_written(monkeypatch, change):
    world, wrote = World(people=2, current=None, queue=[], dj_role={2}), []
    world.guild.me.voice = world.player.channel_id = None

    async def appears_and_falls(*_, **__):
        world.guild.me.voice = NS(channel=world.channel)
        if change == "plays":
            await world.player.process_next()
        elif change == "clear":  # a volta da limpeza guarda as músicas do pedido
            assert isinstance(await world.do.queue_clear(OTHER, expected_queue=world.player.queue.version), Done)
        world.guild.me.voice = None
        raise ConnectionError

    monkeypatch.setattr(Player, "connect", appears_and_falls)
    await world.do.enqueue(ME, new("x", "y"), on_write=wrote.append)
    assert not world.player.queue and wrote == ([True] if change else [True, False])


@pytest.mark.regression
async def test_a_bot_that_enters_and_fails_after_still_plays(monkeypatch):
    world = World(people=2)
    world.without_player()

    async def enters_and_fails(player, *_, **__):
        player.channel_id, player.guild.me.voice = 50, NS(channel=world.channel)
        raise ConnectionError

    monkeypatch.setattr(Player, "connect", enters_and_fails)
    with pytest.raises(ConnectionError):
        await world.do.enqueue(ME, new("x"))
    assert world.player.done == ["next"] and world.player.current.unique_id == "x"


async def test_a_player_that_lost_the_call_takes_no_request():
    world = World(people=2)
    world.guild.me.voice = None
    assert kind(await world.do.enqueue(ME, new())) == "refused:no_player:reconnecting" and not world.player.queue


def no_perm(name):
    return lambda w: w.bot_perms.update({name: False})


def full_call(world):
    world.channel.user_limit = 2


def another_of_ours(world):
    other = NS(user=NS(id=901), identifier="b", music=NS(players={}), bot_ready=True, gateway_up=lambda _: True)
    other.get_guild = lambda _: None
    world.pool.get_all_bots = lambda: [world.bot, other]
    world.channel.voice_states[901] = NS()


def another_bot(world):
    world.guild_data["check_other_bots_in_vc"] = True
    world.channel.members.append(NS(id=77, bot=True))


def in_another_call(world):
    world.guild.me.voice = NS(channel=NS(id=51, voice_states={}))


def no_node(world):
    world.bot.get_cog("Music").get_best_node.side_effect = GenericError("sem servidor")


def leaves_while_reading(world):
    async def read(*_, **__):
        world.leave(1)
        return {"player_controller": {"channel": None}, "check_other_bots_in_vc": False}

    world.bot.get_data = read


REFUSALS = {
    "connect": (no_perm("connect"), "no_voice_permission"),
    "speak": (no_perm("speak"), "no_voice_permission"),
    "write": (no_perm("send_messages"), "no_text_channel"),
    "full": (full_call, "call_full"),
    "ours": (another_of_ours, "other_bot"),
    "other": (another_bot, "other_bot"),
    "busy": (in_another_call, "no_free_bot"),
    "node": (no_node, "node_unavailable"),
    "gateway": (lambda w: setattr(w, "gateway", False), "bot_unavailable"),
    "left": (leaves_while_reading, "not_in_voice"),
    "outside": (lambda w: w.leave(1), "not_in_voice"),
}


@pytest.mark.parametrize("case", list(REFUSALS))
async def test_a_bot_that_cannot_join_creates_no_player(case):
    world = World(people=2)
    world.without_player()
    prepare, code = REFUSALS[case]
    prepare(world)
    assert kind(await world.do.enqueue(ME, new())) == f"refused:{code}" and world.created == []


async def test_the_jukebox_channel_is_where_the_player_writes():
    world = World(people=2)
    world.without_player()
    jukebox = NS(id=9, permissions_for=world.channel.permissions_for)
    world.bot.get_channel = {9: jukebox}.get
    world.guild_data["player_controller"] = {"channel": "9"}
    assert isinstance(await world.do.enqueue(ME, new()), Done) and world.player.text_channel is jukebox


async def made_by_a_command(world):
    """O player que o comando 77 da pessoa 1 criou e ainda prepara."""
    build, music = world.without_player().build_player, world.cog(Music)
    music.build_player = build
    await music.create_player(world.inter(1), world.bot, world.guild, NS(id=3), guild_data={})
    return Actor(1, "command", 1, 900)


@pytest.mark.parametrize("door", ["play", "embed_add", "jukebox_channel"])
async def test_a_player_made_for_a_refused_request_does_not_stay(door):
    """O comando cria o player antes de pedir; se a pessoa sai da call no meio, ele não fica parado no servidor."""
    world = World(people=2)
    await made_by_a_command(world)
    world.leave(1)
    with pytest.raises(NoVoice):
        await DOORS[door][0](world)
    assert world.player.done == ["destroy"]


@pytest.mark.regression
@pytest.mark.parametrize("leaves", [False, True])
async def test_a_refused_request_keeps_the_player_another_one_is_preparing(leaves):
    world = World(people=2)
    actor = await made_by_a_command(world)
    assert kind(await world.do.enqueue(ME, new(), replace=True)) == "refused:forbidden:not_dj"
    assert world.player.done == []
    if leaves:
        world.leave(1)
    asked = await world.do.enqueue(actor, new(), request=77, connect=AsyncMock())
    assert kind(asked) == ("refused:not_in_voice" if leaves else "done")
    assert world.player.done == (["destroy"] if leaves else ["next"])


async def test_a_command_connects_its_own_way():
    world, connect = World(people=2), AsyncMock()
    actor = await made_by_a_command(world)
    assert isinstance(await world.do.enqueue(actor, new(), connect=connect), Done)
    connect.assert_awaited_once_with(world.player)
    assert world.player.done == ["next"]


async def test_on_a_stage_the_bot_takes_a_speaker_place(monkeypatch):
    world = World(people=1)
    monkeypatch.setattr(bring.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(bring.disnake, "StageChannel", NS)
    world.bot_perms["mute_members"], world.guild.me.edit = True, AsyncMock()
    await bring.join_voice(world.player, world.channel)
    world.guild.me.edit.assert_awaited_once_with(suppress=False)
