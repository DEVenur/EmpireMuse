"""As vagas de busca do player (PT-23): poucas ao mesmo tempo no bot inteiro e menos ainda por call, para muita gente buscando junto não
levar o nó de áudio a um bloqueio. Quem não acha vaga espera a vez; uma call cheia não segura quem está em outra."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Hashable
from contextlib import asynccontextmanager
from typing import Any


class Seats:
    def __init__(self, total: int, per_call: int) -> None:
        self._total, self._per_call = total, per_call
        self._busy: Counter[Hashable] = Counter()
        self._waiting: list[tuple[Hashable, asyncio.Future[None]]] = []  # por ordem de chegada

    @property
    def busy(self) -> int:
        return self._busy.total()

    def _free(self, call: Hashable) -> bool:
        return self.busy < self._total and self._busy[call] < self._per_call

    @asynccontextmanager
    async def hold(self, call: Hashable, running: list[asyncio.Task[Any]]) -> AsyncIterator[None]:
        """``running`` recebe os pedidos feitos com a vaga: ela só volta quando o último termina, mesmo que ninguém mais os espere."""
        if self._free(call):
            self._busy[call] += 1
        else:
            await self._wait(call)
        try:
            yield
        finally:
            self._leave_after(call, running)

    def _leave_after(self, call: Hashable, running: list[asyncio.Task[Any]]) -> None:
        left = {task for task in running if not task.done()}
        if not left:
            self._leave(call)
            return

        def ended(task: asyncio.Task[Any]) -> None:
            left.discard(task)
            if not left:
                self._leave(call)

        for task in tuple(left):
            task.add_done_callback(ended)

    async def _wait(self, call: Hashable) -> None:
        entry = (call, asyncio.get_running_loop().create_future())
        self._waiting.append(entry)
        try:
            await entry[1]
        except asyncio.CancelledError:
            if entry in self._waiting:
                self._waiting.remove(entry)
            elif not entry[1].cancelled():
                self._leave(call)  # a vaga chegou junto com o cancelamento: volta para os outros
            raise

    def _leave(self, call: Hashable) -> None:
        self._busy[call] -= 1
        if not self._busy[call]:
            del self._busy[call]
        for entry in list(self._waiting):
            waiting, seat = entry
            if self._free(waiting) and not seat.done():
                self._waiting.remove(entry)
                self._busy[waiting] += 1
                seat.set_result(None)
