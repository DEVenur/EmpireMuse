"""A ordem de vez no balde que o bot inteiro divide: quem toca agora passa na frente. Relógio e espera são dublês."""

import asyncio

import pytest

from empiremuse.utils.radio.directory import TokenBucket
from empiremuse.utils.turns import Turn, Turns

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
