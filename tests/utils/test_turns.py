"""A ordem de vez no balde que o bot inteiro divide: quem toca agora passa na frente. Relógio e espera são dublês."""

import asyncio

import pytest

from empiremuse.utils.radio.directory import TokenBucket
from empiremuse.utils.turns import OneAtATime, Turn, Turns

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds / 3  # três esperam ao mesmo tempo
        await asyncio.sleep(0)


async def test_the_most_urgent_goes_first_whatever_the_order_of_arrival():
    clock, done = Clock(), []
    turns = Turns(TokenBucket(1.0, 1.0, clock=clock), sleep=clock.sleep, monotonic=clock)
    await turns.take(Turn.REFRESH, 1)  # a única ficha

    async def ask(turn):
        assert await turns.take(turn, 60)
        done.append(turn)

    await asyncio.gather(*(ask(turn) for turn in (Turn.REFRESH, Turn.SIMILAR, Turn.AUTOPLAY)))

    assert done == [Turn.AUTOPLAY, Turn.SIMILAR, Turn.REFRESH]


async def test_who_gives_up_spends_nothing_and_leaves_the_way_free():
    clock = Clock()
    bucket = TokenBucket(0.01, 1.0, clock=clock)
    turns = Turns(bucket, sleep=clock.sleep, monotonic=clock)
    await turns.take(Turn.AUTOPLAY, 1)

    assert await turns.take(Turn.AUTOPLAY, 5) is False
    clock.now += 100
    assert await turns.take(Turn.REFRESH, 0) is True


@pytest.mark.regression
async def test_the_last_try_is_at_the_deadline_never_after_it():
    """PR 324 (CodeRabbit): a espera de 0,25 s passava do prazo, e a ficha que chegava depois dele ainda valia."""
    clock = Clock()
    clock.sleep = lambda seconds: _advance(clock, seconds)
    turns = Turns(TokenBucket(1.0, 1.0, clock=clock), sleep=clock.sleep, monotonic=clock)
    await turns.take(Turn.AUTOPLAY, 0)  # a única ficha

    assert await turns.take(Turn.AUTOPLAY, 0.9) is False and clock.now == pytest.approx(1000.9)


async def _advance(clock, seconds):
    clock.now += seconds
    await asyncio.sleep(0)


async def test_a_screen_that_never_stops_asking_leaves_one_in_three_to_the_lists():
    """T-1127, M2: uma pessoa que trocava de música sem parar parava os mixes e as rádios."""
    clock, done = Clock(), []
    turns = Turns(TokenBucket(1.0, 1.0, clock=clock), sleep=clock.sleep, monotonic=clock)

    async def ask(turn, times):
        for _ in range(times):
            assert await turns.take(turn, 600)
            done.append(turn)

    await asyncio.gather(*(ask(Turn.SIMILAR, 4) for _ in range(3)), ask(Turn.REFRESH, 4))

    assert [place for place, turn in enumerate(done) if turn is Turn.REFRESH] == [
        3,
        6,
        9,
        12,
    ]  # a primeira ficha saiu antes de a lista chegar


@pytest.mark.parametrize(
    ("first", "second", "together"),
    [(Turn.SIMILAR, Turn.AUTOPLAY, True), (Turn.AUTOPLAY, Turn.SIMILAR, False), (Turn.SIMILAR, Turn.SIMILAR, False)],
)
async def test_only_who_is_as_urgent_or_more_holds_a_reading(first, second, together):
    readings, held, entered = OneAtATime(), asyncio.Event(), []

    async def read(turn, until=None):
        async with readings.reading("música", turn):
            entered.append(turn)
            if until:
                await until.wait()

    asking = [asyncio.create_task(read(first, held))]
    await asyncio.sleep(0)
    asking.append(asyncio.create_task(read(second)))
    for _ in range(5):
        await asyncio.sleep(0)
    assert entered == ([first, second] if together else [first])

    held.set()
    await asyncio.gather(*asking)
    assert entered == [first, second]
