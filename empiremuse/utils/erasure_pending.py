"""A pendência de apagamento no banco local: os passos que faltam de um apagamento começado e não terminado.

Sai só quando nenhum passo falta, em todos os bots; senão fica com exatamente os que faltam e a próxima subida refaz só eles. Uma
gravação que falha nunca deixa no lugar uma pendência mais estreita que a devida: o pedido novo só apaga depois de gravar a pendência
inteira, e a retomada só estreita a que leu. Só o id, a origem, os passos e as subidas vão ao banco; nenhum valor apagado.
``ResumesPending`` é a retomada na subida, parte do ``ErasureService``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any, Optional

from empiremuse.rules.erasure import ERASURE_STEPS, PLAYER_SESSIONS_KEY, pending_steps

logger = logging.getLogger("empiremuse.utils.erasure")  # o mesmo canal da auditoria do apagamento

PENDING_DB, PENDING_COLLECTION = "erasure", "pending"
PENDING_FIELDS = ("source", "owner_id", "grant_id")
RESUME_MAX_BOOTS = 3  # subidas contadas até a pendência parcial virar ERROR (nunca é desistida)
RESUME_LOGIN_POLL_S = 1.0  # com sessões no MongoDB a retomada espera os bots fazerem login
RESUME_LOGIN_MAX_S = 10 * 60  # depois disto segue sem o bot que não entrou; as sessões dele ficam pendentes
WRITE_ATTEMPTS = 2  # uma gravação ou remoção da pendência que falha é tentada de novo uma vez, na hora
EMIT = {"empiremuse_emit": True}  # o agregador de logs não junta estas linhas


def boots_of(marker: Mapping[str, Any]) -> int:
    boots = marker.get("boots", 0)
    return boots if isinstance(boots, int) and not isinstance(boots, bool) and boots >= 0 else 0


def origin_of(marker: Mapping[str, Any]) -> dict[str, Any]:
    return {field: marker.get(field) for field in PENDING_FIELDS}


class PendingErasures:
    def __init__(self, database: Callable[[], Any]) -> None:
        self._database = database

    async def scan(self) -> tuple[list[int], list[int]]:
        """Os ids com passos pendentes e os das pendências já terminadas (a remoção falhou). Levanta se o banco não pôde ser lido."""
        open_ids: list[int] = []
        done_ids: list[int] = []
        async for doc in self._database().iter_data(db_name=PENDING_COLLECTION, collection=PENDING_DB):
            (open_ids if pending_steps(doc) else done_ids).append(int(doc["_id"]))
        return open_ids, done_ids

    async def read(self, user_id: int) -> Optional[dict]:
        return await self._database().find_doc(user_id, db_name=PENDING_COLLECTION, collection=PENDING_DB)

    async def reset(self, user_id: int, origin: Mapping[str, Any]) -> bool:
        """Um pedido novo recomeça a pendência inteira (os passos e as subidas de uma anterior não valem para ele)."""
        return await self.save(user_id, {**origin, "steps": None, "boots": 0})

    async def save(self, user_id: int, entry: Mapping[str, Any]) -> bool:
        """Grava todos os campos (o ``$set`` não deixa sobrar o estado de uma pendência anterior). Falso se não gravou."""
        return await self._attempt(
            "gravada",
            lambda: self._database().update_data(
                user_id, dict(entry), db_name=PENDING_COLLECTION, collection=PENDING_DB, cached=False
            ),
        )

    async def progress(self, user_id: int, origin: Mapping[str, Any], missing: frozenset[str], *, boots: int) -> None:
        """Os passos que ainda faltam no meio de uma execução; se a gravação falha, fica a anterior, mais larga."""
        await self.save(user_id, {**origin, "steps": sorted(missing), "boots": boots})

    async def drop(self, user_id: int) -> bool:
        return await self._attempt(
            "removida",
            lambda: self._database().delete_data(user_id, db_name=PENDING_COLLECTION, collection=PENDING_DB),
        )

    @staticmethod
    async def _attempt(what: str, write: Callable[[], Any]) -> bool:
        for attempt in range(1, WRITE_ATTEMPTS + 1):
            try:
                await write()
                return True
            except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
                level = logging.ERROR if attempt == WRITE_ATTEMPTS else logging.WARNING
                logger.log(level, "Apagamento: pendência não %s (%s)", what, type(exc).__name__)
        return False

    async def settle(self, user_id: int, origin: Mapping[str, Any], missing: frozenset[str], *, boots: int) -> None:
        """Depois de uma execução, ao vivo ou retomada: sai sem passo faltando, senão fica com exatamente os que faltam.

        Se a gravação falha, fica a pendência anterior, que pede ao menos estes passos: a inteira do pedido novo ou a que a retomada leu.
        """
        if not missing:
            # sem remover, a marca de terminada: a próxima subida só a tira, nunca refaz o apagamento
            if not await self.drop(user_id) and not await self.save(user_id, {**origin, "steps": [], "boots": boots}):
                logger.error(
                    "Apagamento: pendência terminada não removida; a próxima subida repete os passos dela, user=%s",
                    user_id,
                    extra=EMIT,
                )
            return
        if boots >= RESUME_MAX_BOOTS:
            logger.error("Apagamento: pendência segue parcial após %d subidas, user=%s", boots, user_id, extra=EMIT)
        if not await self.save(user_id, {**origin, "steps": sorted(missing), "boots": boots}):
            logger.error(
                "Apagamento: pendência não atualizada; fica a anterior, mais larga, user=%s", user_id, extra=EMIT
            )


class ResumesPending:
    """A retomada das pendências na subida, parte do ``ErasureService`` (que fornece o estado e os passos abaixo)."""

    pool: Any
    pending: PendingErasures
    _closing: bool
    _running: int
    _idle: asyncio.Event
    _clock: Callable[[], float]
    _sleep: Callable[[float], Awaitable[Any]]
    _resume_task: Optional[asyncio.Task]
    _run: Callable[..., Awaitable[tuple[Any, Any, frozenset[str]]]]
    _audit: Callable[..., None]
    _schedule_recheck: Callable[[int, Any], None]
    _mark_quietly: Callable[[int], None]
    _settle_quietly: Callable[[], None]

    async def resume_pending(self) -> None:
        """Na subida, antes do gateway: refaz os passos que o processo anterior não terminou. Nunca levanta.

        A sepultura sai já. Com sessões do player no MongoDB a marcação delas precisa do id do bot, que só existe depois do login:
        aí a retomada roda em segundo plano, quando os bots tiverem entrado ou depois de ``RESUME_LOGIN_MAX_S``."""
        try:
            pending, done = await self.pending.scan()
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Apagamento: pendências não lidas (%s)", type(exc).__name__)
            return
        for user_id in done:  # terminadas: só saem, sem sepultura nem nova execução
            await self.pending.drop(user_id)
        if not pending:
            return
        for user_id in pending:
            self._mark_quietly(user_id)
        if self._awaiting_login():
            self._resume_task = asyncio.get_running_loop().create_task(self._resume_after_login(pending))
        else:
            await self._resume_all(pending)

    def _awaiting_login(self) -> bool:
        return any(bot.config.get("MONGO") and bot.user is None for bot in self.pool.get_all_bots())

    def _bots_unready(self) -> bool:
        """Um bot sem login ou que não subiu: o passo dele nem rodou."""
        return self._awaiting_login() or bool(
            getattr(self.pool, "failed_bots", None) and (getattr(self.pool, "config", None) or {}).get("MONGO")
        )

    async def _resume_after_login(self, pending: list[int]) -> None:
        """Espera o login com prazo: depois dele a retomada segue, e a marcação nas sessões do bot sem login falha e fica pendente."""
        deadline = self._clock() + RESUME_LOGIN_MAX_S
        while self._awaiting_login():
            if self._closing:
                self._log_deferred(len(pending))
                return
            if self._clock() >= deadline:
                logger.warning("Apagamento: bot sem login após %d s; a retomada segue sem ele", RESUME_LOGIN_MAX_S)
                break
            await self._sleep(RESUME_LOGIN_POLL_S)
        await self._resume_all(pending)

    @staticmethod
    def _log_deferred(count: int) -> None:
        logger.warning("Apagamento: desligamento antes da retomada; %d pendências ficam para a próxima subida", count)

    async def _resume_all(self, pending: list[int]) -> None:
        for index, user_id in enumerate(pending):
            if self._closing:
                self._log_deferred(len(pending) - index)
                return
            try:
                await self._resume(user_id)
            except Exception as exc:  # noqa: BLE001 - uma pendência ruim não para a subida nem as outras
                logger.warning("Apagamento: pendência não retomada (%s)", type(exc).__name__)
        self._settle_quietly()

    async def _resume(self, user_id: int) -> None:
        async with self.pool.user_locks.lock(user_id):
            if self._closing:  # o desligamento começou enquanto se esperava o lock: a pendência fica como está
                return
            self._idle.clear()  # já conta como em andamento: ``drain`` espera também a leitura abaixo
            self._running += 1
            try:
                await self._resume_locked(user_id)
            finally:
                self._running -= 1
                if not self._running:
                    self._idle.set()

    async def _resume_locked(self, user_id: int) -> None:
        # relida sob o lock: um apagamento pedido enquanto se esperava o login já pode ter mudado ou resolvido esta pendência
        doc = await self.pending.read(user_id)
        if doc is None or self._closing:  # desligamento durante a leitura: a pendência fica como está
            return
        steps = pending_steps(doc)
        if not steps:  # terminada enquanto se esperava (a remoção tinha falhado): só sai
            await self.pending.drop(user_id)
            return
        full = steps == ERASURE_STEPS
        origin = origin_of(doc)
        started = self._clock()
        progress = partial(self.pending.progress, user_id, origin, boots=boots_of(doc))
        snapshot, report, missing = await self._run(user_id, None if full else steps, progress)
        # a subida conta com os bots prontos ou quando falta mais que as sessões: um token quebrado de vez ainda chega ao ERROR
        counts = not self._closing and (not self._bots_unready() or bool(missing - {PLAYER_SESSIONS_KEY}))
        await self.pending.settle(user_id, origin, missing, boots=boots_of(doc) + int(counts))
        duration_ms = max(0, int((self._clock() - started) * 1000))
        self._audit(user_id, origin["source"] or "slash", report, origin["owner_id"], origin["grant_id"], duration_ms)
        if full:  # só os passos que faltavam: a passada 2 compararia com o que a pessoa criou depois do apagamento
            self._schedule_recheck(user_id, snapshot)
