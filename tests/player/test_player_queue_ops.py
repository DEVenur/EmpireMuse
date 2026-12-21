"""A fila no serviço: quem muda a dos outros (só o DJ de verdade), as próprias músicas e o desfazer de 30 s."""

from copy import copy
import random
from collections import deque

import pytest

from empiremuse.player.results import Actor, Done, Refused
from empiremuse.utils.music.models.player_state import PlayerStateMixin
from tests.player.test_player_service import kind
from tests.support.player_world import World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

ME, OTHER = Actor(1, guild_id=1), Actor(2, guild_id=1)
NOT_DJ = "refused:forbidden:not_dj"

OPS = {
    "remove_of_another": (lambda w: w.do.queue_remove(ME, ["b"]), "acd"),
    "mixed_remove": (lambda w: w.do.queue_remove(ME, ["a", "b"]), "cd"),
    "mixed_clear": (lambda w: w.do.queue_clear(ME, track_ids=["a", "b"]), "cd"),
    "clear": (lambda w: w.do.queue_clear(ME), ""),
    "move": (lambda w: w.do.queue_move(ME, ["d"], before_id="b"), "adbc"),
    "move_own": (lambda w: w.do.queue_move(ME, ["a"]), "bcda"),
    "shuffle": (lambda w: w.do.queue_shuffle(ME), "dcba"),
    "reverse": (lambda w: w.do.queue_reverse(ME), "dcba"),
    "rotate": (lambda w: w.do.queue_rotate(ME, "c"), "cdab"),
    "jump": (lambda w: w.do.queue_jump(ME, "c"), "datualab"),
}


def queue_of(world):
    return "".join(track.unique_id for track in world.player.queue)


def queue_world(who="real_dj", **kw):
    """A pessoa 1 age como ``who``; na fila, ``a`` é dela e ``b``, ``c`` e ``d`` são das pessoas 2 e 3."""
    queue = [song("a", 1), song("b", 2), song("c", 3), song("d", 2)]
    dj_role = {1} if who == "real_dj" else ()
    world = World(people=3, requester=1 if who == "requester" else 2, queue=queue, dj_role=dj_role, **kw)
    world.player.named_dj |= {1} if who == "named" else set()
    world.player.dj |= {1} if who == "self_promoted" else set()
    world.player.player_creator = 1 if who == "creator" else None
    return world


@pytest.mark.parametrize("restricted", [False, True], ids=["free", "restricted"])
@pytest.mark.parametrize("who", ["real_dj", "named", "requester", "creator", "self_promoted", "nobody"])
@pytest.mark.parametrize("op", list(OPS))
async def test_only_a_real_dj_changes_the_queue_of_others(op, who, restricted, monkeypatch):
    monkeypatch.setattr(random, "sample", lambda tracks, size: tracks[::-1])  # um sorteio pode repetir a ordem
    world = queue_world(who, restrict_mode=restricted)
    before = (queue_of(world), world.player.queue.version, set(world.player.dj))
    result = await OPS[op][0](world)
    if who in ("real_dj", "named"):
        assert isinstance(result, Done) and OPS[op][1] == queue_of(world)
        assert result.queue_version == world.player.queue.version != before[1]
    else:
        assert kind(result) == NOT_DJ and not world.player.votes.ballots
        assert (queue_of(world), world.player.queue.version) == before[:2]
    assert world.player.dj == before[2]


@pytest.mark.parametrize("restricted", [False, True], ids=["free", "restricted"])
@pytest.mark.parametrize("remove", ["queue_remove", "queue_clear"])
async def test_everybody_takes_their_own_songs_out(remove, restricted):
    world = queue_world("nobody", restrict_mode=restricted)
    chosen = {"track_ids": ["a"]}
    assert isinstance(await getattr(world.do, remove)(ME, **chosen), Done)
    assert queue_of(world) == "bcd" and world.player.dj == set()


async def test_a_suggestion_belongs_to_nobody():
    world = queue_world("nobody")
    world.player.queue_autoplay.append(song("s", 1, autoplay=True))
    assert kind(await world.do.queue_remove(ME, ["s"])) == NOT_DJ
    world.player.named_dj.add(1)
    assert isinstance(await world.do.queue_remove(ME, ["s"]), Done) and not world.player.queue_autoplay


@pytest.mark.parametrize(
    ("ask", "answer"),
    [
        (lambda w: w.do.queue_move(ME, ["a"], expected_queue="1.99"), "queue_changed"),
        (lambda w: w.do.queue_shuffle(ME, expected_queue="1.99"), "queue_changed"),
        (lambda w: w.do.queue_clear(ME, expected_queue="1.99"), "queue_changed"),
        (lambda w: w.do.queue_move(ME, ["a"], before_id="gone"), "queue_changed"),
        (lambda w: w.do.queue_move(ME, ["a"], before_id="a"), "queue_changed"),
        (lambda w: w.do.queue_remove(ME, ["gone"]), "queue_changed"),
        (lambda w: w.do.queue_rotate(ME, "gone"), "queue_changed"),
        (lambda w: w.do.queue_rotate(ME, "a"), "unchanged:already_next"),
    ],
)
async def test_an_action_on_a_queue_that_changed_does_nothing(ask, answer):
    world = queue_world()
    version = world.player.queue.version
    assert kind(await ask(world)) == f"refused:{answer}" and world.player.queue.version == version


# ---------------------------------------------------------------------- desfazer


async def cleared(**kw):
    world = queue_world(**kw)
    result = await world.do.queue_clear(ME)
    assert result.fields["undo"]["expires_ms"] == 30_000
    return world, result.fields["undo"]["id"]


async def newer(world):
    world.player.queue.append(song("e", 1))
    await world.do.queue_remove(ME, ["e"])


async def ended(world):
    await world.player.destroy()
    await world.player.closing


async def radio_started(world):
    world.player.radio_epoch += 1


async def erased(world):
    world.service.forget_user(1)


async def erased_requester(world):
    world.service.forget_user(3)


async def nothing(world):
    pass


async def another_song(world):
    world.player.current = song("outra", 2)


@pytest.mark.parametrize(
    ("actor", "seconds", "meanwhile", "answer"),
    [
        (ME, 29.9, nothing, "done"),
        (ME, 1, another_song, "done"),
        (ME, 30, nothing, "refused:undo_expired"),
        (OTHER, 1, nothing, "refused:undo_expired"),
        (ME, 1, newer, "refused:undo_expired"),
        (ME, 1, ended, "refused:no_player"),
        (ME, 1, radio_started, "refused:undo_expired"),
        (ME, 1, erased, "refused:undo_expired"),
        (ME, 1, erased_requester, "refused:undo_expired"),
    ],
)
async def test_the_same_person_undoes_the_last_change_within_30_seconds(actor, seconds, meanwhile, answer):
    world, undo_id = await cleared()
    world.player.named_dj.add(2)  # nem outro DJ de verdade desfaz
    await meanwhile(world)
    world.now += seconds
    result = await world.do.queue_undo(actor, undo_id)
    assert kind(result) == answer and queue_of(world) == ("abcd" if answer == "done" else "")
    if answer == "done":
        assert result.fields["added"] == 4 and result.queue_version == world.player.queue.version
        assert kind(await world.do.queue_undo(actor, undo_id)) == "refused:undo_expired"  # uma vez só


async def test_a_removed_song_goes_back_to_its_place_and_songs_that_came_later_stay():
    world = queue_world("nobody")
    undo_id = (await world.do.queue_remove(ME, ["a"])).fields["undo"]["id"]
    world.player.queue.append(song("e", 3))
    assert isinstance(await world.do.queue_undo(ME, undo_id), Done) and queue_of(world) == "abcde"


@pytest.mark.parametrize(("option", "length"), [(5, 3), (0, 1998)])
async def test_undo_stops_at_the_ceiling_and_says_how_many_did_not_fit(option, length):
    world, undo_id = await cleared()
    world.bot.config["QUEUE_MAX_ENTRIES"] = option
    world.player.queue.extend(song(f"n{n}", 2) for n in range(length))
    result = await world.do.queue_undo(ME, undo_id)
    assert (result.fields["added"], result.fields["skipped"]) == (2, 2)
    assert len(world.player.queue) == length + 2


@pytest.mark.regression
@pytest.mark.parametrize(("ceiling", "added"), [(30, 1), (2, 0)])
async def test_undo_of_a_suggestion_uses_the_room_of_the_suggestions(ceiling, added):
    """A fila cheia não conta; a lista de sugestões cheia descartaria outra pela ponta, então nada volta."""
    world = queue_world()
    world.bot.config["QUEUE_MAX_ENTRIES"] = 4
    world.player.queue_autoplay = deque([song(uid, 900, autoplay=True) for uid in "st"], maxlen=ceiling)
    undo_id = (await world.do.queue_remove(ME, ["s"])).fields["undo"]["id"]
    if not added:
        world.player.queue_autoplay.append(song("u", 900, autoplay=True))
    result = await world.do.queue_undo(ME, undo_id)
    assert (result.fields["added"], result.fields["skipped"]) == (added, 1 - added)
    assert "".join(t.unique_id for t in world.player.queue_autoplay) == ("st" if added else "tu")


async def replaced(world):
    world.player.queue_undo = copy(world.player.queue_undo)


@pytest.mark.regression
@pytest.mark.parametrize("meanwhile", [erased, erased_requester, radio_started, replaced])
async def test_undo_checks_its_record_again_after_the_last_wait(meanwhile):
    world, undo_id = await cleared()
    world.bot.config["QUEUE_MAX_ENTRIES"] = 50

    async def is_owner(_):
        await meanwhile(world)
        return False

    world.bot.is_owner = is_owner
    assert kind(await world.do.queue_undo(ME, undo_id)) == "refused:undo_expired"
    assert not world.player.queue


async def test_undo_with_nothing_playing_starts_the_queue_again():
    world, undo_id = await cleared()
    world.player.current = None
    assert isinstance(await world.do.queue_undo(ME, undo_id), Done)
    assert world.player.current.unique_id == "a" and queue_of(world) == "bcd"


@pytest.mark.parametrize("op", ["jump", "move", "rotate", "reverse"])
async def test_a_change_without_undo_offers_none(op):
    assert "undo" not in (await OPS[op][0](queue_world())).fields


async def test_the_end_of_the_player_drops_the_undo():
    world, _ = await cleared()
    world.player.guild_id = 404
    world.player._last_guild = type("Gone", (), {"me": None})()
    world.player.played.clear()
    for task in ("idle_task", "message_updater_task", "members_timeout_task"):
        setattr(world.player, task, None)
    await PlayerStateMixin.cleanup(world.player)
    assert world.player.queue_undo is None


async def test_a_member_out_of_the_call_changes_nothing():
    world = queue_world()
    world.leave(1)
    for ask in (world.do.queue_clear(ME), world.do.queue_remove(ME, ["a"]), world.do.queue_undo(ME, "x")):
        assert isinstance(await ask, Refused)
    assert queue_of(world) == "abcd"
