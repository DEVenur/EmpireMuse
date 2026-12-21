"""Qual call o serviço do player usa, quando o seek é "perto do fim" e a versão da fila. Regras puras."""

import pytest

from empiremuse.player.call import AMBIGUOUS, Sighting, choose_call
from empiremuse.player.authority import END_GUARD_MS, near_end
from empiremuse.player.track_queue import TrackQueue

A, B = Sighting(bot_id=1, guild_id=10, channel_id=100), Sighting(bot_id=2, guild_id=20, channel_id=200)


@pytest.mark.critical
@pytest.mark.parametrize(
    ("sightings", "expected"),
    [
        ([], None),
        ([A], A),
        ([A, A._replace(bot_id=3)], A),  # dois players na mesma call: o primeiro bot, como hoje
        ([A, A._replace(bot_id=3, channel_id=101)], AMBIGUOUS),  # os caches de dois bots discordam da call
        ([A, B], AMBIGUOUS),  # voz em outro servidor vista por outro gateway
    ],
)
def test_two_different_calls_for_one_person_are_ambiguous(sightings, expected):
    assert choose_call(sightings) == expected


@pytest.mark.critical
@pytest.mark.parametrize(("left_ms", "expected"), [(29_000, True), (30_000, False), (31_000, False)])
def test_seek_is_near_the_end_with_less_than_30_seconds_left(left_ms, expected):
    duration = 200_000
    assert END_GUARD_MS == 30_000
    assert near_end(duration - left_ms, duration) is expected


MUTATIONS = {
    "append": lambda q: q.append("x"),
    "appendleft": lambda q: q.appendleft("x"),
    "extend": lambda q: q.extend(["x"]),
    "extendleft": lambda q: q.extendleft(["x"]),
    "insert": lambda q: q.insert(1, "x"),
    "pop": lambda q: q.pop(),
    "popleft": lambda q: q.popleft(),
    "remove": lambda q: q.remove("a"),
    "clear": lambda q: q.clear(),
    "rotate": lambda q: q.rotate(1),
    "reverse": lambda q: q.reverse(),
    "setitem": lambda q: q.__setitem__(0, "x"),
    "delitem": lambda q: q.__delitem__(0),
    "iadd": lambda q: q.__iadd__(["x"]),
    "imul": lambda q: q.__imul__(2),
}


@pytest.mark.critical
@pytest.mark.parametrize("change", MUTATIONS.values(), ids=MUTATIONS.keys())
def test_every_mutation_of_the_queue_moves_the_version(change):
    queue = TrackQueue(["a", "b"], epoch=7)
    before = queue.version
    change(queue)
    assert queue.version != before and queue.version.startswith("7.")


@pytest.mark.critical
def test_reading_the_queue_keeps_the_version():
    queue = TrackQueue(["a", "b"], epoch=7)
    before = queue.version
    _ = (list(queue), len(queue), queue[0], "a" in queue, queue.count("a"), queue.index("b"), queue.copy())
    assert queue.version == before == "7.0"
