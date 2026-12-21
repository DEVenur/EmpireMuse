"""O ``TTLCache`` esconde o que venceu, mas só o solta na próxima escrita: com dado de pessoa, isso é guardar além do prazo. Este o solta na hora."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any, TypeVar

from cachetools import TTLCache

SLACK_S = 1.0  # o laço pode acordar um instante antes do prazo

K = TypeVar("K")
V = TypeVar("V")


def on_the_loop(wait: float, call: Callable[[], Any]) -> None:
    asyncio.get_running_loop().call_later(wait, call)


class ExpiringCache(TTLCache[K, V]):
    """Cada escrita marca a própria limpeza em ``later``; quem escreve está no laço."""

    def __init__(
        self,
        maxsize: float,
        ttl: float,
        *,
        timer: Callable[[], float] = time.monotonic,
        later: Callable[[float, Callable[[], Any]], Any] = on_the_loop,
    ) -> None:
        super().__init__(maxsize, ttl, timer=timer)
        self._later = later

    def __setitem__(self, key: K, value: V) -> None:
        super().__setitem__(key, value)
        self._later(self.ttl + SLACK_S, self.expire)

    def forget(self, key: K) -> None:
        """Tira ``key`` da memória, vencida ou não (o ``pop`` não enxerga a vencida)."""
        self.expire()
        self.pop(key, None)
