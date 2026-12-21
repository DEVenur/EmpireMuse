"""As contas ligadas de cada pessoa em ``global.user_connections`` (contrato do player, I7): um documento por pessoa, com o id dela.

Toda gravação roda sob ``pool.user_locks`` (o mesmo do apagamento de dados), relê o documento e grava com compare-and-set em ``rev``; a que
começou antes de um apagamento, ou cuja sessão acabou na espera, é descartada. Quem chama fala com a rede ANTES e nunca segura o lock.
A conta sai depois de 180 dias sem uso (``expire_forever``), com o recurso ligado ou não. O log leva só o tipo da falha.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence, Set
from contextlib import asynccontextmanager, contextmanager
from datetime import date
from typing import Any, NamedTuple, Optional

from empiremuse.rules.erasure import GLOBAL_DB
from empiremuse.rules.user_connections import Connection, entries_of, expired, from_doc, to_entries, used_on, utc_day
from empiremuse.utils.db import stored_rev

logger = logging.getLogger(__name__)

CONNECTIONS_DB = "user_connections"
CAS_ATTEMPTS = 2  # o lock já ordena este processo: a segunda é para outro processo no meio de um deploy
SWEEP_INTERVAL_S = 24 * 60 * 60


class ConnectionsUnavailable(Exception):
    """O banco falhou."""


class ConnectionWriteDropped(Exception):
    """Os dados da pessoa foram apagados, ou a sessão acabou, depois do começo do pedido: nada foi gravado."""


class Writer(NamedTuple):
    """Quem grava. ``read_at``: ``erasure_tombstones.now()`` do começo do pedido; ``alive``: a sessão ainda vale?"""

    user_id: int
    read_at: float
    alive: Callable[[], bool]


class UserConnections:
    def __init__(self, pool: Any, *, wall_clock: Callable[[], float] = time.time) -> None:
        self._pool, self._wall_clock = pool, wall_clock
        self._linking: list[tuple[int, set[str]]] = []  # as ligações em curso: de quem e o que foi desligado no meio

    def now(self) -> float:
        return self._wall_clock()

    def writer(self, user_id: int, alive: Callable[[], bool]) -> Writer:
        """Chamado no começo do pedido, antes de qualquer leitura ou espera."""
        return Writer(user_id, self._pool.erasure_tombstones.now(), alive)

    async def all(self, user_id: int) -> tuple[Connection, ...]:
        return from_doc(await self._find(user_id), self._today())

    @contextmanager
    def linking(self, user_id: int) -> Iterator[Set[str]]:
        """Uma ligação em curso; o que ela dá são os serviços que a pessoa desligou desde então, para ``replace`` não os trazer de volta."""
        entry: tuple[int, set[str]] = (user_id, set())
        self._linking.append(entry)
        try:
            yield entry[1]
        finally:
            self._linking = [other for other in self._linking if other is not entry]

    async def replace(
        self, writer: Writer, connections: Sequence[Connection], unlinked: Set[str] = frozenset()
    ) -> tuple[Connection, ...]:
        """A lista inteira, sem os serviços de ``unlinked``: a conta que não veio desta vez sai. Devolve o que ficou."""
        async with self._writing(writer):
            kept = tuple(connection for connection in connections if connection.type not in unlinked)
            await self._change(writer.user_id, lambda _entries: to_entries(kept))
            return kept

    async def disconnect(self, writer: Writer, type_: str) -> None:
        async with self._writing(writer):
            await self._change(
                writer.user_id,
                lambda entries: [e for e in entries if not (isinstance(e, dict) and e.get("type") == type_)],
            )
            for user_id, unlinked in self._linking:
                if user_id == writer.user_id:
                    unlinked.add(type_)

    async def use(self, writer: Writer, type_: str) -> Optional[Connection]:
        """A conta ligada, com o uso de hoje anotado (uma gravação por dia); ``None`` se não há.

        Não há espera entre soltar o lock e devolver: quem começa um trabalho com a conta logo em seguida não passa à frente de um
        ``disconnect`` ou de um apagamento, que ainda vai cancelá-lo."""
        async with self._writing(writer):
            today = self._today()
            linked = from_doc(await self._find(writer.user_id), today)
            found = next((connection for connection in linked if connection.type == type_), None)
            if found is None or found.last_used_day == today.isoformat():
                return found
            marked = used_on(found, today)
            await self._change(
                writer.user_id,
                lambda entries: [
                    {**e, "last_used_day": marked.last_used_day}
                    if isinstance(e, dict) and e.get("type") == type_
                    else e
                    for e in entries
                ],
            )
            return marked

    async def expire(self) -> int:
        """Tira de todos os documentos as contas sem uso há 180 dias; devolve quantos mudaram."""
        today, changed = self._today(), 0
        async for doc in self._pool.database.iter_data(db_name=CONNECTIONS_DB, collection=GLOBAL_DB):
            if not self._has_expired(doc, today):
                continue
            try:  # um documento que falha não segura a limpeza dos outros
                user_id = int(doc["_id"])
                async with self._pool.user_locks.lock(user_id):
                    await self._change(user_id, lambda entries: [e for e in entries if not expired(e, today)])
            except (ConnectionsUnavailable, ValueError) as error:
                logger.warning("Contas ligadas: um documento não foi limpo (%s)", type(error).__name__)
                continue
            changed += 1
        return changed

    @staticmethod
    def _has_expired(doc: Any, today: date) -> bool:
        entries = entries_of(doc)
        return not entries or any(expired(entry, today) for entry in entries)

    @asynccontextmanager
    async def _writing(self, writer: Writer) -> AsyncIterator[None]:
        """O lock do usuário, com o apagamento e a sessão conferidos já dentro dele."""
        async with self._pool.user_locks.lock(writer.user_id):
            if self._pool.erasure_tombstones.stale(writer.user_id, writer.read_at) or not writer.alive():
                raise ConnectionWriteDropped
            yield

    async def _change(self, user_id: int, change: Callable[[list[Any]], list[Any]]) -> None:
        """Com o lock na mão. Sem conta nenhuma não sobra documento."""
        for _ in range(CAS_ATTEMPTS):
            doc = await self._find(user_id)
            entries = change(entries_of(doc))
            if doc is None:
                if not entries:
                    return
                saved = await self._ask("save_doc_cas", user_id, {"connections": entries, "rev": 1}, expected_rev=None)
            else:
                rev = stored_rev(doc)
                if not isinstance(rev, int):  # estragado: não há com o que comparar, e o documento é refeito
                    # quem já não estava lá foi apagado por outro processo depois da leitura: nada volta sem ler de novo
                    deleted = await self._ask("delete_many", [str(user_id)]) == 1
                    saved = deleted and (
                        not entries
                        or await self._ask(
                            "save_doc_cas", user_id, {"connections": entries, "rev": 1}, expected_rev=None
                        )
                    )
                elif entries:
                    new = {"connections": entries, "rev": rev + 1}
                    saved = await self._ask("save_doc_cas", user_id, new, expected_rev=rev)
                else:
                    saved = await self._ask("delete_doc_cas", user_id, expected_rev=rev)
            if saved:
                return
        raise ConnectionsUnavailable

    async def _find(self, user_id: int) -> Optional[dict[str, Any]]:
        found: Optional[dict[str, Any]] = await self._ask("find_doc", user_id)
        return found

    async def _ask(self, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return await getattr(self._pool.database, method)(
                *args, db_name=CONNECTIONS_DB, collection=GLOBAL_DB, **kwargs
            )
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Contas ligadas: o banco falhou em %s (%s)", method, type(error).__name__)
            raise ConnectionsUnavailable from error

    def _today(self) -> date:
        return utc_day(self._wall_clock())


async def expire_forever(
    connections: UserConnections, *, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
) -> None:
    """Na subida e a cada dia. Uma falha fica para a próxima volta."""
    while True:
        try:
            if changed := await connections.expire():
                logger.info("Contas ligadas: %d documento(s) com conta sem uso há 180 dias", changed)
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Contas ligadas: a limpeza das sem uso falhou (%s)", type(error).__name__)
        await sleep(SWEEP_INTERVAL_S)
