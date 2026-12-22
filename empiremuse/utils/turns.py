"""A ordem de vez no que o bot inteiro divide (um balde, uma leitura): quem toca agora passa na frente de quem só mostra ou renova uma lista."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable
from contextlib import AsyncExitStack, asynccontextmanager
from enum import IntEnum
from typing import Protocol
from weakref import WeakValueDictionary

POLL_S = 0.25
PASSED_MAX = 2  # quantas vezes seguidas a tela passa na frente de uma lista em segundo plano que espera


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
    """Uma ficha do balde por vez, para quem tem a vez mais urgente entre os que esperam. As listas em segundo plano têm uma parte garantida diante da
    tela (uma a cada ``PASSED_MAX + 1``): quem troca de música sem parar não para as rádios e os mixes. Diante do autoplay, não."""

    def __init__(
        self, bucket: Bucket, *, sleep: Callable[[float], Awaitable[None]], monotonic: Callable[[], float]
    ) -> None:
        self._bucket, self._sleep, self._monotonic = bucket, sleep, monotonic
        self._waiting: Counter[Turn] = Counter()
        self._passed = 0

    def _first(self, turn: Turn) -> bool:
        if self._waiting[Turn.REFRESH] and self._passed >= PASSED_MAX and turn is not Turn.AUTOPLAY:
            return turn is Turn.REFRESH and not self._waiting[Turn.AUTOPLAY]
        return not any(count and other < turn for other, count in self._waiting.items())

    async def take(self, turn: Turn, wait_s: float) -> bool:
        """Espera a vez por até ``wait_s``; falso = não chegou, e nenhuma ficha foi gasta."""
        deadline = self._monotonic() + wait_s
        self._waiting[turn] += 1
        try:
            last = False
            while not (self._first(turn) and self._bucket.try_acquire()):
                left = deadline - self._monotonic()
                if last or left <= 0:
                    return False
                last = left <= POLL_S  # a última tentativa é no prazo, nunca depois dele
                await self._sleep(min(POLL_S, left))
            if turn is Turn.REFRESH:
                self._passed = 0
            elif turn is Turn.SIMILAR and self._waiting[Turn.REFRESH]:
                self._passed += 1
            return True
        finally:
            self._waiting[turn] -= 1


class OneAtATime:
    """Uma leitura por vez de cada chave, para duas perguntas iguais fazerem uma só. Quem é menos urgente espera quem é mais, nunca o contrário: senão o
    autoplay ficaria atrás da espera de uma tela. Quem entra confere a memória antes de ler."""

    def __init__(self) -> None:
        self._locks: WeakValueDictionary[tuple[Hashable, Turn], asyncio.Lock] = WeakValueDictionary()

    @asynccontextmanager
    async def reading(
        self, key: Hashable, turn: Turn, wait_s: float | None = None, busy: type[Exception] = TimeoutError
    ) -> AsyncIterator[None]:
        async with AsyncExitStack() as held:
            try:
                async with asyncio.timeout(wait_s):
                    await held.enter_async_context(self._locks.setdefault((key, turn), asyncio.Lock()))
                    for urgent in Turn:
                        if urgent < turn and (other := self._locks.get((key, urgent))) is not None:
                            async with other:
                                pass
            except TimeoutError:
                raise busy from None
            yield
