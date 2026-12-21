"""O gosto da call no player: uma música pronta por vez, quando ela é jogada fora, e o que conta como recusa."""

import asyncio
from collections import deque
from types import SimpleNamespace as NS

import pytest

from empiremuse.cogs.player_resume import PlayerSession
from empiremuse.music_cog.skip import SkipMixin
from empiremuse.player.results import Actor, Done
from empiremuse.rules.song_names import song_key
from empiremuse.serialization import session
from empiremuse.utils.music.models import playback_steps
from empiremuse.utils.music.models.next_song import deezer_track
from empiremuse.utils.music.models.player_autoqueue import PlayerAutoqueueMixin
from tests.support.formato_sessao import gravar, jogador_completo
from tests.support.player_world import BOT_ID, Player
from tests.support.taste_world import TasteWorld, artist_of, deezer_song, track

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

ME, OTHER, THIRD = (Actor(uid, guild_id=1) for uid in (1, 2, 3))
SIMILAR = {"Agora": ["A", "B", "C", "D", "E"], "Pedida": ["P1", "P2"]}


async def playing(requester=1, **kw):
    """Uma música começou com a fila vazia, e a próxima já foi escolhida."""
    world = TasteWorld(requester=requester, similar=SIMILAR, **kw)
    world.player.song_started(world.player.current)
    await world.settle()
    return world


def refused(world):
    return [entry.song.title for entry in world.player.taste.refused]


def is_gone(world, title):
    return song_key(NS(artist=artist_of(title), title=title)) in world.player.taste.gone


# ---------------------------------------------------------------------- a próxima


async def test_one_song_is_ready_while_the_song_plays_and_the_next_one_is_it():
    world = await playing()
    (ready,) = world.ready()

    assert ready in SIMILAR["Agora"]
    assert (await world.player.next_suggestion()).track.info["title"] == ready and world.ready() == []


@pytest.mark.parametrize("state", [{"autoplay": False}, {"loop": "current"}, {"radio_id": "r"}, {"station": NS()}])
async def test_nothing_is_chosen_when_the_autoplay_does_not_choose_the_next(state):
    world = TasteWorld(similar=SIMILAR)
    for name, value in state.items():
        setattr(world.player, name, value)
    world.player.song_started(world.player.current)
    await world.settle()

    assert world.ready() == [] and world.asked == []


async def test_a_request_throws_the_suggestion_away():
    world = await playing()

    assert isinstance(await world.do.enqueue(ME, [track("Pedida", 1)]), Done)

    assert world.ready() == [] and [t.title for t in world.player.queue] == ["Pedida"]


@pytest.mark.parametrize("moment", ["request", "radio", "closing"])
async def test_a_choice_that_became_old_is_not_queued(moment):
    world = TasteWorld(similar=SIMILAR)
    world.gate.clear()
    world.player.song_started(world.player.current)
    await asyncio.sleep(0)
    if moment == "request":
        world.player.queue.append(track("Pedida"))
    else:
        setattr(world.player, "radio_mode" if moment == "radio" else "is_closing", NS(track=None))
    world.gate.set()
    await world.settle()

    assert world.ready() == []


async def test_a_request_during_the_choice_plays_first(monkeypatch):
    class WithQueue(Player):
        get_autoqueue_tracks = PlayerAutoqueueMixin.get_autoqueue_tracks

    world = TasteWorld(similar=SIMILAR, player=WithQueue)
    world.player.current = None
    world.gate.clear()
    req = NS(track=None)
    picking = asyncio.create_task(playback_steps._pn_next_track(world.player, req))
    for _ in range(3):
        await asyncio.sleep(0)
    world.player.queue.append(track("Pedida"))
    world.gate.set()

    assert await picking is False and req.track.title == "Pedida" and world.ready() == []


async def test_the_suggestion_that_did_not_play_is_not_drawn_again():
    world = await playing()
    first = (await world.player.next_suggestion()).track.info["title"]
    second = (await world.player.next_suggestion()).track.info["title"]

    assert is_gone(world, first) and second != first


async def test_who_asked_and_leaves_the_call_changes_the_next():
    world = await playing()
    world.player.song_started(track("Pedida", 2))
    await world.settle()
    world.player.queue_autoplay.clear()
    world.player.queue_autoplay.append(track("Velha", BOT_ID))
    cog = world.cog(SkipMixin)
    voice = {"deaf": False, "self_deaf": False}

    async def leaves(uid):
        member = world.people[uid]
        world.leave(uid)
        await SkipMixin.skip_vote_recount(cog, member, NS(channel=world.channel, **voice), NS(channel=None, **voice))
        await world.settle()

    await leaves(3)  # não pediu nada: a próxima é a mesma
    assert world.ready() == ["Velha"]
    await leaves(2)
    assert world.ready() and world.ready() != ["Velha"]


async def test_turning_the_autoplay_on_chooses_and_off_throws_away():
    world = await playing()

    await world.do.autoplay(ME, on=False)
    await world.settle()
    assert world.ready() == []
    await world.do.autoplay(ME, on=True)
    await world.settle()
    assert len(world.ready()) == 1


# ---------------------------------------------------------------------- recusas


async def skip_by_dj(world):
    await world.do.skip(ME)


async def skip_by_vote(world):
    for actor in (ME, OTHER):
        await world.do.vote_skip(actor)


@pytest.mark.parametrize(
    ("requester", "dj", "position", "leave", "counts"),
    [
        (2, {1}, 50_000, skip_by_dj, True),
        (BOT_ID, {1}, 50_000, skip_by_dj, True),
        (3, (), 50_000, skip_by_vote, True),
        (1, {1}, 50_000, skip_by_dj, False),  # a própria
        (2, {1}, 100_000, skip_by_dj, False),  # já na metade
    ],
    ids=["dj", "dj_on_autoplay", "vote", "own", "after_half"],
)
async def test_what_the_call_did_not_want_is_refused(requester, dj, position, leave, counts):
    world = await playing(requester, dj_role=dj)
    world.player.position = position

    await leave(world)

    assert "next" in world.player.done  # a música saiu nos cinco casos
    assert refused(world) == (["Agora"] if counts else [])


async def test_a_suggestion_taken_out_gives_way_to_another_and_does_not_return():
    world = await playing(dj_role={1})
    (first,), (title,) = world.player.queue_autoplay, world.ready()

    await world.do.queue_remove(ME, [first.unique_id])
    await world.settle()

    assert is_gone(world, title) and refused(world) == []
    assert world.ready() and world.ready() != [title]


async def test_jumping_to_the_suggestion_plays_it_and_refuses_nothing():
    world = await playing(2, dj_role={1})
    (ready,) = world.player.queue_autoplay

    assert isinstance(await world.do.queue_jump(ME, ready.unique_id), Done)

    assert world.player.current is ready and refused(world) == []


async def test_back_keeps_the_autoplay_song_for_after():
    world = await playing(BOT_ID, dj_role={1})
    world.player.played.append(track("Antes", 2))

    await world.do.back(ME)

    assert world.player.current.title == "Antes" and [t.title for t in world.player.queue] == ["Agora"]
    assert refused(world) == []


# ---------------------------------------------------------------------- memória


async def test_a_song_that_starts_again_counts_once_and_the_one_of_the_bot_is_not_taste():
    world = await playing()
    world.player.song_started(world.player.current)
    world.player.song_started(track("Sorteada", BOT_ID))

    assert [entry.song.title for entry in world.player.taste.asked] == ["Agora"]
    assert [song.title for song in world.player.taste.recent] == ["Agora", "Sorteada"]


async def test_the_erasure_of_a_person_takes_their_taste_and_chooses_again():
    world = await playing()
    world.player.song_started(track("Pedida", 2))
    await world.settle()

    world.service.forget_user(2)
    await world.settle()

    assert {entry.user_id for entry in world.player.taste.asked} == {1} and len(world.ready()) == 1


async def test_the_session_with_a_suggestion_is_read_by_the_schema_of_the_version_before():
    """O esquema não mudou: a versão anterior lê a sessão, com ``lastfm_artists`` vazio e uma sugestão na lista dela."""
    suggestion = deezer_track(TasteWorld().player, deezer_song("7")._replace(isrc="BRXXX8900001"))
    cog = PlayerSession.__new__(PlayerSession)
    cog.bot = TasteWorld().bot
    data = await gravar(cog, jogador_completo(queue_autoplay=deque([suggestion])))

    read = session.decode_session(session.encode_session(data))

    assert read["lastfm_artists"] == [] and [row["title"] for row in read["queue_autoplay"]] == ["7"]


async def test_a_session_of_the_version_before_brings_the_taste_and_one_suggestion():
    world = TasteWorld(similar=SIMILAR)
    cog = NS(bot=NS(pool=NS(process_track_cls=lambda items, playlists=None: (list(items), playlists))))
    data = {
        "queue": [],
        "played": [track("Antes", 2), track("Sorteada", BOT_ID)],
        "queue_autoplay": [track("Velha 1", BOT_ID), track("Velha 2", BOT_ID)],
        "failed_tracks": [],
        "lastfm_artists": ["Djavan"],
    }

    PlayerSession._restore_tracks(cog, world.player, data, radio_session=False)
    world.player.song_resumed(world.player.current)

    assert world.ready() == ["Velha 1"]
    assert [(e.song.title, e.user_id) for e in world.player.taste.asked] == [("Antes", 2), ("Agora", 1)]
    assert [song.title for song in world.player.taste.recent] == ["Antes", "Sorteada", "Agora"]
