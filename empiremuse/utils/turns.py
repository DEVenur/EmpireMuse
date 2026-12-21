"""A ordem de vez num balde que o bot inteiro divide: quem toca agora passa na frente de quem só mostra ou renova uma lista."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Awaitable, Callable
from enum import IntEnum
from typing import Protocol

POLL_S = 0.25


class TokenBucket:
    """Token bucket: ``rate`` por segundo, rajada de até ``capacity``. O relógio vem de fora."""

    def __init__(self, rate: float, capacity: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.rate, self.capacity, self._clock = rate, capacity, clock
        self._tokens = capacity
        self._at = clock()

    def try_acquire(self, reserve: float = 0.0) -> bool:
        """Pega uma ficha se sobrar ao menos ``reserve`` depois dela (a reserva é de quem tem prioridade)."""
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._at) * self.rate)
        self._at = now
        if self._tokens >= 1 + reserve:
            self._tokens -= 1
            return True
        return False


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
