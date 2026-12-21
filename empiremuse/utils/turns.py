"""A ordem de vez num balde que o bot inteiro divide: quem toca agora passa na frente de quem só mostra ou renova uma lista."""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from enum import IntEnum
from typing import Protocol

POLL_S = 0.25


class Turn(IntEnum):
    """Quem pede, do mais urgente para o menos."""

    AUTOPLAY = 0
    SIMILAR = 1  # "Parecidas", na tela
    REFRESH = 2  # as listas das rádios e os mixes, em segundo plano


class Bucket(Protocol):
    def try_acquire(self) -> bool: ...


class Turns:
    """Uma ficha do balde por vez, para quem tem a vez mais urgente entre os que esperam."""

    def __init__(
        self, bucket: Bucket, *, sleep: Callable[[float], Awaitable[None]], monotonic: Callable[[], float]
    ) -> None:
        self._bucket, self._sleep, self._monotonic = bucket, sleep, monotonic
        self._waiting: Counter[Turn] = Counter()

    def _first(self, turn: Turn) -> bool:
        return not any(count and other < turn for other, count in self._waiting.items())

    async def take(self, turn: Turn, wait_s: float) -> bool:
        """Espera a vez por até ``wait_s``; falso = não chegou, e nenhuma ficha foi gasta."""
        deadline = self._monotonic() + wait_s
        self._waiting[turn] += 1
        try:
            while not (self._first(turn) and self._bucket.try_acquire()):
                if self._monotonic() >= deadline:
                    return False
                await self._sleep(POLL_S)
            return True
        finally:
            self._waiting[turn] -= 1
