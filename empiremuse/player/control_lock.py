"""O lock das ações de um player (núcleo 3): uma só forma de segurá-lo, e a conta de votos adiada enquanto ele está ocupado."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Optional

OnWait = Optional[Callable[[], Awaitable[Any]]]


class LockBusy(Exception):
    """O lock não ficou livre a tempo."""


class ControlLock:
    """``recount_pending``: uma mudança na call chegou com o lock ocupado; quem o solta por último manda refazer a conta."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._users = 0  # quem segura e quem espera
        self.recount_pending = False

    @property
    def busy(self) -> bool:
        return self._users > 0

    @asynccontextmanager
    async def hold(self, wait_s: float, on_wait: OnWait = None) -> AsyncIterator[None]:
        """Segura o lock, esperando até ``wait_s`` (``LockBusy`` depois). ``on_wait`` só é chamado se ele já está ocupado."""
        waits = self.busy
        self._users += 1
        try:
            if waits and on_wait is not None:
                await on_wait()
            try:
                await asyncio.wait_for(self._lock.acquire(), wait_s)
            except TimeoutError:
                raise LockBusy from None
            try:
                yield
            finally:
                self._lock.release()
        finally:
            self._users -= 1
