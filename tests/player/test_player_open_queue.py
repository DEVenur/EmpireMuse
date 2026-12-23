"""Fila aberta: quem está na call põe música (também no modo restrito), até ``QUEUE_CAP_PER_PERSON`` esperando; o DJ não tem teto."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from empiremuse.cogs.music_settings import PlayerSettings
from empiremuse.music_cog.player_control import placement_note, refusal
from empiremuse.panel.services.player import PlayerForm
from empiremuse.player.call import resolve_call
from empiremuse.player.queue_rules import LOOPED, QUEUE_CAP_PER_PERSON, free_slots
from empiremuse.player.refs import requested
from empiremuse.player.results import Actor, Done, Voted
from empiremuse.player.service import PlayerControlService
from empiremuse.utils.music.models import player_events
from empiremuse.player.snapshot import me_section, read_scene
from tests.player.test_player_service import kind
from tests.support.player_world import World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

ME, DJ = Actor(1, guild_id=1), Actor(2, guild_id=1)
CAPPED = "refused:queue_full:queue_cap"


def call(**kw):
    kw.setdefault("requester", 3)
    return World(people=3, dj_role={2}, **kw)


def approving(world):
    world.bot.get_data.return_value = {**world.bot.get_data.return_value, "queue_approval": True}
    return world


def songs(*uids, by=1):
    return [song(uid, by) for uid in uids]


def waiting(world):
    return "".join(track.unique_id for track in world.player.queue)


def left(world, uid=1):
    scene = read_scene(resolve_call(world.pool, uid), {"djroles": ["777"]})
    return me_section(scene, world.people[uid], others_in_queue=False)["can"]["add_left"]


@pytest.mark.parametrize("restricted", [False, True], ids=["free", "restricted"])
async def test_the_fifth_song_enters_the_sixth_waits_for_a_slot(restricted):
    # o que toca (da própria pessoa), o dos outros e as sugestões não contam
    queue = [song("o", 3), song("s", 1, autoplay=True)]
    world = call(requester=1, queue=queue, restrict_mode=restricted)
    for uid in "abcde":
        world.now += 60
        assert isinstance(await world.do.enqueue(ME, songs(uid)), Done)

    world.now += 60
    full = await world.do.enqueue(ME, songs("f"))

    assert kind(full) == CAPPED and full.fields["limit"] == QUEUE_CAP_PER_PERSON == 5
    assert waiting(world) == "osabcde" and left(world) == 0
    assert "5" in refusal(world.player.tr, full).text
    world.player.queue.remove(world.player.queue[2])  # a primeira dela começou a tocar
    world.now += 60
    assert left(world) == 1 and isinstance(await world.do.enqueue(ME, songs("f")), Done)


async def test_a_list_enters_only_up_to_the_free_slots_and_says_so():
    world = call(queue=songs("a", "b"))

    result = await world.do.enqueue(ME, songs("c", "d", "e", "f", "g"))

    assert (result.fields["added"], result.fields["skipped"], result.fields["cap"]) == (3, 2, 5)
    assert waiting(world) == "abcde"
    note = placement_note(world.player.tr, result, world.player)
    assert "3" in note and "5" in note and "chegou ao limite" not in note


async def test_a_real_dj_has_no_cap():
    world = call()

    result = await world.do.enqueue(DJ, songs(*"abcdefg", by=2))

    assert result.fields["added"] == 7 and "cap" not in result.fields and left(world, 2) is None


async def test_who_only_started_the_player_has_the_cap():
    world = call(player_creator=1)

    assert (await world.do.enqueue(ME, songs(*"abcdefg"))).fields["added"] == 5


async def test_songs_waiting_for_the_dj_count_in_the_same_five():
    world = approving(call(queue=songs("a", "b")))

    asked = await world.do.enqueue(ME, songs("c", "d", "e", "f"))

    assert asked.fields["placed"] == "request" and (asked.fields["skipped"], asked.fields["cap"]) == (1, 5)
    assert [track.unique_id for track in world.player.requests.items[0].tracks] == ["c", "d", "e"]
    assert free_slots(world.player.queue, world.player.requests.items, 1, looping=False) == 0
    assert kind(await world.do.enqueue(ME, songs("g"))) == CAPPED
    assert kind(await world.do.enqueue(ME, songs("c"))) == "refused:unchanged:already_requested"


async def test_another_persons_song_asked_again_counts_for_who_asked():
    class Kept(NS):  # como a faixa de verdade: quem pediu vem do ``info``
        requester = property(lambda self: self.info["extra"]["requester"])

    def played(uid):
        data = {key: value for key, value in vars(song(uid)).items() if key != "requester"}
        data["info"] = {**data["info"], "extra": {"requester": 3}}
        return Kept(**data)

    history = [played(uid) for uid in "abcdefg"]
    world = call()
    world.player.played.extend(history)

    result = await world.do.enqueue(ME, history)

    assert result.fields["added"] == 5 and {track.requester for track in world.player.queue} == {1}
    assert kind(await world.do.enqueue(ME, list(world.player.played))) == CAPPED
    assert {track.requester for track in history} == {3}  # o histórico não muda de dono


@pytest.mark.parametrize(
    ("op", "args"),
    [("pause", ()), ("volume", (50,)), ("loop", ("queue",)), ("seek", (10_000,))],
)
async def test_restricted_mode_still_keeps_the_other_controls(op, args):
    world = call(restrict_mode=True)

    assert kind(await getattr(world.do, op)(ME, *args)) == "refused:forbidden:restricted"


async def test_restricted_mode_lets_a_member_vote_to_skip():
    world = call(restrict_mode=True)

    assert isinstance(await world.do.skip(ME), Voted)


def guild_world():
    world = call(restrict_mode=True)
    world.player.process_save_queue = AsyncMock()
    return world


@pytest.mark.parametrize(("before", "saved", "after"), [(True, False, False), (False, False, True)])
async def test_the_panel_save_reaches_the_live_player_only_when_the_value_changes(before, saved, after):
    world = guild_world()  # o player ligou o modo pelo ``/restrict_mode``: salvar outra coisa não o desliga

    ctx = NS(pool=world.pool, guild_id=1)
    await PlayerForm().effects(ctx, {"enable_restrict_mode": before}, {"enable_restrict_mode": saved})

    assert world.player.restrict_mode is after


async def test_the_bot_menu_save_reaches_the_live_player():
    world = guild_world()
    world.pool.servers = NS(patch=AsyncMock())
    data = {"autoplay": False, "check_other_bots_in_vc": False, "enable_restrict_mode": True}
    data.update(queue_approval=False, default_player_volume=100)
    view = PlayerSettings(NS(guild_id=1), world.bot, data)
    view.enable_restrict_mode = False

    await view.save_data()

    assert world.player.restrict_mode is False
    view.stop()


@pytest.mark.parametrize("who", [ME, DJ], ids=["member", "dj"])
async def test_an_undo_does_not_take_a_member_past_the_cap(who):
    world = call(queue=songs(*"abcde", by=who.user_id))
    removed = await world.do.queue_remove(who, ["a", "b"])
    world.now += 1
    assert isinstance(await world.do.enqueue(who, songs("f", by=who.user_id)), Done)

    undone = await world.do.queue_undo(who, removed.fields["undo"]["id"])

    expected = (1, 1) if who is ME else (2, 0)
    assert (undone.fields["added"], undone.fields["skipped"]) == expected


@pytest.mark.regression
async def test_restricted_mode_puts_the_requesters_stop_to_a_vote():
    world = call(requester=1, restrict_mode=True)
    scene = read_scene(resolve_call(world.pool, 1), {"djroles": ["777"]})

    assert me_section(scene, world.people[1], others_in_queue=False)["can"]["stop"] == "vote"
    assert isinstance(await world.do.stop(ME), Voted) and world.player.done == []
    assert isinstance(await world.do.skip(ME), Done)  # pular a própria música continua direto


async def looped_song(monkeypatch, *, skipped=False):
    """A fila em repetição, com quatro músicas da pessoa 1 esperando e a quinta que acaba de acabar."""
    monkeypatch.setattr(player_events.asyncio, "sleep", AsyncMock())
    world = call(queue=songs("b", "c", "d", "e"))
    world.player.loop = "queue"
    ended = song("a", 1)
    ended.__dict__.update(info={"extra": {}}, duration=200_000, is_stream=False, track_loops=0, autoplay=False)
    player = NS(queue=world.player.queue, last_track=ended, loop="queue", is_previows_music=False, played=[])

    await player_events.PlayerEventsMixin.track_end(player, ignore_track_loop=skipped)

    assert waiting(world) == "bcdea"
    return world, ended


@pytest.mark.regression
async def test_songs_the_queue_loop_brings_back_do_not_take_the_cap(monkeypatch):
    world, ended = await looped_song(monkeypatch)

    assert left(world) == 1
    assert LOOPED not in requested(ended, 1).info["extra"]  # pedida de novo, volta a contar


@pytest.mark.regression
async def test_a_skipped_song_that_loops_back_still_takes_the_cap(monkeypatch):
    world, _ = await looped_song(monkeypatch, skipped=True)

    assert left(world) == 0


@pytest.mark.regression
@pytest.mark.parametrize("mode", ["off", "current"])
async def test_turning_the_queue_loop_off_makes_its_songs_count_again(monkeypatch, mode):
    world, ended = await looped_song(monkeypatch)
    world.player.loop = False
    assert left(world) == 0  # sem a repetição a marca não vale
    world.player.loop = "queue"
    world.player.current = song("z", 3)
    world.player.current.info = {"extra": {}}
    world.player.prepare_suggestion = lambda: None

    await PlayerControlService._set_loop(world.player, mode)
    await PlayerControlService._set_loop(world.player, "queue")

    assert left(world) == 0 and LOOPED not in ended.info["extra"]
