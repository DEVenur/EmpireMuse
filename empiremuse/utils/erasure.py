"""Apagamento dos dados de um membro: serviço, sepultura por usuário e segunda passada.

O serviço é único e recebe o ``user_id`` já resolvido pela porta (slash, painel ou, depois da confirmação do titular, o comando do dono);
a regra "só o próprio membro" vale na porta. Apagar o que não existe é sucesso, uma falha de armazenamento vira ``PARTIAL`` e nenhum texto
de exceção, valor apagado ou arquivo de log é tocado aqui. As regras puras ficam em ``empiremuse/rules/erasure.py``.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, Optional

from empiremuse.rules.erasure import (
    ANONYMIZED,
    ERASE_CONCURRENCY,
    ERASE_RECHECK_S,
    ERASE_TOMBSTONE_S,
    ERASURE_STEPS,
    INTERNAL_KEY,
    MEMORY_KEY,
    PLAYER_SESSIONS_KEY,
    RATE_WINDOW_S,
    SAVED_QUEUE_KEY,
    STORES,
    ErasureReport,
    ErasureStatus,
    StoreAction,
    StoreRef,
    StoreResult,
    allow_erasure,
    build_report,
    custom_favorite_key_matches,
    fingerprint,
    missing_steps,
    only_defaults,
    pending_steps,
    read_is_stale,
    reset_to_default,
    resurrected_paths,
    written_before,
)
from empiremuse.utils.music import session_store
from empiremuse.rules.user_cleanup import UserCleanupError
from empiremuse.utils.db import stored_rev
from empiremuse.utils.music.audio_sources import spotify_profile

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logger = logging.getLogger(__name__)

Source = Literal["slash", "panel", "owner"]
SOURCES = frozenset({"slash", "panel", "owner"})
CAS_ATTEMPTS = 3
USERS = next(store for store in STORES if store.key == "users")
SCROBBLES = next(store for store in STORES if store.key == "scrobbles")
PENDING_DB, PENDING_COLLECTION = "erasure", "pending"  # banco local: apagamentos começados e não terminados
RESUME_MAX_BOOTS = 3  # subidas com os bots prontos até a pendência parcial virar ERROR (nunca é desistida)
RESUME_LOGIN_POLL_S = 1.0  # com sessões no MongoDB a retomada espera os bots fazerem login
RESUME_LOGIN_MAX_S = 10 * 60  # depois disto segue sem o bot que não entrou; as sessões dele ficam pendentes
PENDING_FIELDS = ("source", "owner_id", "grant_id")
BOOT_HOLD_MAX_S = 6 * 60 * 60  # um bot que nunca fica pronto segura os ids apagados da subida no máximo isto
BOOT_RECHECK_S = 10 * 60  # de quanto em quanto tempo os ids ainda presos são conferidos
OWNED = tuple(store for store in STORES if store.action is StoreAction.DELETE_OWNED)


class ErasureSessionRevoked(Exception):
    """A sessão foi encerrada enquanto o pedido esperava o lock; nenhuma execução começou."""


class ErasureBusy(Exception):
    """Já há ``ERASE_CONCURRENCY`` apagamentos em andamento no processo; nada foi apagado."""


class ErasureRateLimited(Exception):
    """Passou de um limite por hora; nada foi apagado."""

    def __init__(self, retry_after_s: float) -> None:
        super().__init__("erasure rate limited")
        self.retry_after_s = retry_after_s


class ErasureTombstones:
    """Sepultura por usuário, só em memória: guarda quando o apagamento aconteceu, por ``ttl_s``.

    Quem lê ``global.users`` ou ``scrobbles.users`` para depois gravar (ou encher cache) captura ``read_at = now()`` ANTES de ler e, antes de
    gravar, pergunta ``stale(user_id, read_at)``: verdadeiro significa "houve apagamento depois da leitura" (``mark`` roda duas vezes por
    execução: o segundo é o FIM da exclusão) ou "a leitura é velha demais", e o resultado é descartado.
    """

    def __init__(self, ttl_s: float = ERASE_TOMBSTONE_S, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_s
        self._clock = clock
        self._erased_at: dict[int, float] = {}
        self._ended_ms: dict[
            int, int
        ] = {}  # a hora de parede do fim do apagamento, a que a passada 2 compara com ``created_at``
        # S-56: quem foi apagado desde a subida, sem prazo, até a retomada das sessões de TODOS os bots acabar (``None`` depois)
        self._boot_erased: Optional[set[int]] = set()
        self._resumes = 0  # retomadas de player em andamento
        self._boot_deadline = clock() + BOOT_HOLD_MAX_S
        self._recheck: Optional[asyncio.TimerHandle] = None

    def now(self) -> float:
        return self._clock()

    def ended(self, user_id: int, wall_ms: int) -> None:
        """O apagamento terminou nesta hora de parede (ainda com o lock do usuário)."""
        self._ended_ms[int(user_id)] = wall_ms

    def not_before(self, user_id: int, wall_ms: int) -> int:
        """A hora de uma gravação nova: depois do fim do último apagamento, mesmo que o relógio de parede tenha voltado. Só o que é novo
        passa do fim; o que voltou de antes guarda a hora antiga e a passada 2 ainda o leva."""
        ended = self._ended_ms.get(int(user_id))
        return wall_ms if ended is None else max(wall_ms, ended + 1)

    def mark(self, user_id: int) -> None:
        self.prune()
        self._erased_at[int(user_id)] = self._clock()
        if self._boot_erased is not None:
            self._boot_erased.add(int(user_id))

    def erased_for_resume(self, user_id: int) -> bool:
        """A retomada marca o que a sessão gravada trouxe desta pessoa: apagada desde a subida (enquanto há retomada por acabar) ou com
        sepultura viva, seja qual for a hora da leitura (as sepulturas são do processo: toda sessão ainda não retomada é mais velha)."""
        user_id = int(user_id)
        if self._boot_erased is not None and user_id in self._boot_erased:
            return True
        erased_at = self._erased_at.get(user_id)
        return erased_at is not None and self._clock() - erased_at < self._ttl

    @property
    def boot_erased(self) -> frozenset[int]:
        return frozenset(self._boot_erased or ())

    @property
    def boot_expired(self) -> bool:
        """Passou ``BOOT_HOLD_MAX_S`` desde a subida: um bot que nunca ficou pronto não segura mais o conjunto."""
        return self._clock() >= self._boot_deadline

    def plan_recheck(self, check: Callable[[], None]) -> None:
        """Marca uma nova conferência da subida daqui a ``BOOT_RECHECK_S``, uma por vez."""
        if self._recheck is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def run() -> None:
            self._recheck = None
            check()

        self._recheck = loop.call_later(BOOT_RECHECK_S, run)

    def resume_started(self) -> None:
        self._resumes += 1

    def resume_ended(self) -> None:
        self._resumes = max(0, self._resumes - 1)

    def end_boot(self) -> None:
        """Toda retomada de todos os bots acabou: o conjunto da subida sai (sem efeito se ainda há uma em andamento)."""
        if self._resumes == 0:
            self._boot_erased = None

    def stale(self, user_id: int, read_at: Optional[float]) -> bool:
        """``read_is_stale``: houve apagamento depois da leitura OU a leitura tem ``ttl_s`` ou mais de idade (com ou sem sepultura).

        ``read_at=None`` (hora da leitura desconhecida) falha fechado: sempre velha.
        """
        now = self._clock()
        erased_at = self._erased_at.get(int(user_id))
        if erased_at is not None and now - erased_at >= self._ttl:
            del self._erased_at[int(user_id)]
            self._ended_ms.pop(int(user_id), None)  # o id e a hora saem juntos
            erased_at = None
        return read_is_stale(erased_at, float("-inf") if read_at is None else read_at, now, self._ttl)

    def prune(self) -> None:
        now = self._clock()
        for user_id in [uid for uid, at in self._erased_at.items() if now - at >= self._ttl]:
            del self._erased_at[user_id]
        for user_id in [uid for uid in self._ended_ms if uid not in self._erased_at]:
            del self._ended_ms[user_id]


def _done_resuming(bot: Any, boot_expired: bool) -> bool:
    """O bot não vai mais retomar sessões da subida: já retomou, está pronto sem o cog de sessões (que falhou ao carregar) ou passou o
    prazo sem nunca ficar pronto. Um bot pronto com o cog só conta depois de retomar."""
    if getattr(bot, "player_resumed", False):
        return True
    ready = getattr(bot, "bot_ready", None)
    if ready:
        get_cog = getattr(bot, "get_cog", None)
        return get_cog is not None and get_cog("PlayerSession") is None
    return ready is False and boot_expired


def settle_boot_erasures(pool: Any) -> None:
    """Solta os ids apagados desde a subida quando nenhum bot do pool vai mais retomar sessões e nenhuma retomada de player está
    pendente. Enquanto houver ids presos, confere de novo mais tarde (S-60)."""
    tombstones = pool.erasure_tombstones
    expired = tombstones.boot_expired
    if all(_done_resuming(bot, expired) for bot in pool.get_all_bots()):
        tombstones.end_boot()
    if tombstones.boot_erased:
        tombstones.plan_recheck(partial(settle_boot_erasures, pool))


@dataclass(frozen=True)
class _Snapshot:
    """O que a passada 2 precisa: o sal e as impressões dos campos lidos no passo 1 (só em memória, nunca em log)."""

    salt: bytes
    prints: Mapping[str, str]
    ok: bool = True  # falso: o documento não foi lido e a passada 2 não tem com o que comparar


def _close_rpc(user_id: int) -> bool:
    from empiremuse.web_app import close_rpc_for  # importação tardia: importar o bot não carrega o servidor web

    return close_rpc_for(user_id)


def _boots(marker: Mapping[str, Any]) -> int:
    boots = marker.get("boots", 0)
    return boots if isinstance(boots, int) and not isinstance(boots, bool) and boots >= 0 else 0


class ErasureService:
    def __init__(
        self,
        pool: BotPool,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        rpc_closer: Callable[[int], bool] = _close_rpc,
    ) -> None:
        self.pool = pool
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleep = sleep
        self._rpc_closer = rpc_closer
        self._running = 0
        self._closing = False
        self._idle = asyncio.Event()
        self._idle.set()
        self._ok: dict[int, list[float]] = {}
        self._tries: dict[int, list[float]] = {}
        self._global_runs: list[
            float
        ] = []  # execuções (OK e PARTIAL) de todos: o teto global conta execuções, não só sucessos
        self._tasks: set[asyncio.Task] = set()
        self._resume_task: Optional[asyncio.Task] = None
        # o ``created_at`` mais novo apagado nesta execução: piso do corte da passada 2
        self._newest_ms: dict[int, int] = {}

    @property
    def tombstones(self) -> ErasureTombstones:
        return self.pool.erasure_tombstones

    # ------------------------------------------------------------------ entrada

    async def drain(self) -> None:
        """Impede novas exclusões e espera as que já começaram, sem cancelar seus chamadores."""
        self._closing = True
        await self._idle.wait()

    async def erase_user(
        self,
        user_id: int,
        *,
        source: Source,
        owner_id: Optional[int] = None,
        grant_id: Optional[str] = None,
        still_valid: Optional[Callable[[], bool]] = None,
    ) -> ErasureReport:
        """Apaga tudo o que é do membro (§2 do contrato) e devolve o relatório.

        Levanta ``ErasureRateLimited`` e ``ErasureBusy`` (nada é apagado). Falha de armazenamento e erro inesperado em qualquer passo nunca
        levantam: viram ``PARTIAL`` (``failed=("internal",)`` no segundo caso) e a auditoria e a contagem de limite ainda rodam.
        ``still_valid`` reconfere a sessão sob o lock antes de qualquer execução; falso ou exceção levanta ``ErasureSessionRevoked``.
        Agenda a passada 2 a ``ERASE_RECHECK_S``. ``source="owner"`` exige ``owner_id`` e ``grant_id`` não vazios (vão para a auditoria).

        PEGA o lock do usuário sozinho (``pool.user_locks``): QUEM CHAMA NÃO PODE SEGURÁ-LO (``asyncio.Lock`` não é reentrante; segurar trava
        para sempre). É lento (varre coleções): quem responde a uma interação dá ``defer`` antes de chamar.
        """
        user_id = int(user_id)
        if source not in SOURCES or (source == "owner" and not (owner_id and grant_id)):
            raise ValueError("source/owner_id/grant_id inválidos")
        async with self.pool.user_locks.lock(user_id):
            if still_valid is not None:
                try:
                    valid = still_valid()
                except Exception as exc:
                    logger.warning("apagamento: falha ao conferir sessão (%s)", type(exc).__name__)
                    valid = False
                if valid is not True:
                    raise ErasureSessionRevoked
            if self._closing:
                raise ErasureBusy
            self._check_limits(user_id)
            if self._running >= ERASE_CONCURRENCY:
                raise ErasureBusy
            self._idle.clear()
            self._running += 1
            started = self._clock()
            self._global_runs.append(started)  # reserva antes do primeiro await, inclusive em cancelamento
            try:
                self._mark_quietly(user_id)  # a sepultura vem antes de qualquer espera
                marker = {"source": source, "owner_id": owner_id, "grant_id": grant_id}
                # um pedido novo recomeça a pendência inteira: os passos e as subidas de uma anterior não valem para este. Cortado
                # pelo desligamento antes do fim, é ela que fica e a próxima subida refaz tudo
                await self._save_pending(user_id, {**marker, "steps": None, "boots": 0})
                snapshot, report, missing = await self._run(user_id)
                await self._settle_pending(user_id, marker, missing, boots=0)
            finally:
                self._running -= 1
                if not self._running:
                    self._idle.set()
            self._record(user_id, report.status)
            self._audit(user_id, source, report, owner_id, grant_id, max(0, int((self._clock() - started) * 1000)))
            self._schedule_recheck(user_id, snapshot)
            self._settle_quietly()
        return report

    # ------------------------------------------------------------------ apagamentos cortados pelo desligamento

    async def _save_pending(self, user_id: int, entry: Mapping[str, Any]) -> None:
        """Só o id, a origem, os passos que faltam (``None``: todos) e as subidas. Uma falha ao gravar não impede o apagamento.

        Toda gravação leva todos os campos: o ``$set`` não deixa sobrar o estado de uma pendência anterior."""
        try:
            await self.pool.local_database.update_data(
                user_id, dict(entry), db_name=PENDING_COLLECTION, collection=PENDING_DB, cached=False
            )
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Apagamento: pendência não gravada (%s)", type(exc).__name__)

    async def _drop_pending(self, user_id: int) -> None:
        try:
            await self.pool.local_database.delete_data(user_id, db_name=PENDING_COLLECTION, collection=PENDING_DB)
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Apagamento: pendência não removida (%s)", type(exc).__name__)

    async def _settle_pending(
        self, user_id: int, marker: Mapping[str, Any], missing: frozenset[str], *, boots: int
    ) -> None:
        """A pendência sai só quando nenhum passo falta, em todos os bots; senão fica com exatamente os que faltam, e a próxima subida
        refaz só eles (repetir o resto levaria o que a pessoa criou depois). Vale para o pedido ao vivo e para a retomada."""
        if not missing:
            await self._drop_pending(user_id)
            return
        if boots >= RESUME_MAX_BOOTS:
            logger.error(
                "Apagamento: pendência segue parcial após %d subidas, user=%s",
                boots,
                user_id,
                extra={"empiremuse_emit": True},
            )
        await self._save_pending(user_id, {**marker, "steps": sorted(missing), "boots": boots})

    async def resume_pending(self) -> None:
        """Na subida, antes do gateway: refaz os passos que o processo anterior não terminou. Nunca levanta.

        A sepultura sai já. Com sessões do player no MongoDB a marcação delas precisa do id do bot, que só existe depois do login:
        aí a retomada roda em segundo plano, quando os bots tiverem entrado ou depois de ``RESUME_LOGIN_MAX_S``."""
        try:
            pending = [
                int(doc["_id"])
                async for doc in self.pool.local_database.iter_data(db_name=PENDING_COLLECTION, collection=PENDING_DB)
            ]
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Apagamento: pendências não lidas (%s)", type(exc).__name__)
            return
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
        """Um bot sem login ou que não subiu: o passo dele nem rodou, então a subida não conta."""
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
            # relida sob o lock: um apagamento pedido enquanto se esperava o login já pode ter mudado ou resolvido esta pendência
            doc = await self.pool.local_database.find_doc(user_id, db_name=PENDING_COLLECTION, collection=PENDING_DB)
            if doc is None:
                return
            steps = pending_steps(doc)
            full = steps == ERASURE_STEPS
            marker = {field: doc.get(field) for field in PENDING_FIELDS}
            self._idle.clear()
            self._running += 1
            started = self._clock()
            try:
                snapshot, report, missing = await self._run(user_id, None if full else steps)
                boots = _boots(doc) + int(not self._closing and not self._bots_unready())
                await self._settle_pending(user_id, marker, missing, boots=boots)
            finally:
                self._running -= 1
                if not self._running:
                    self._idle.set()
            duration_ms = max(0, int((self._clock() - started) * 1000))
            self._audit(
                user_id, marker["source"] or "slash", report, marker["owner_id"], marker["grant_id"], duration_ms
            )
            if full:  # só os passos que faltavam: a passada 2 compararia com o que a pessoa criou depois do apagamento
                self._schedule_recheck(user_id, snapshot)

    # ------------------------------------------------------------------ limites

    def _check_limits(self, user_id: int) -> None:
        now = self._clock()
        decision = allow_erasure(self._ok.get(user_id, ()), self._tries.get(user_id, ()), self._global_runs, now)
        if not decision.allowed:
            raise ErasureRateLimited(decision.retry_after_s)

    def _record(self, user_id: int, status: ErasureStatus) -> None:
        now = self._clock()
        self._tries.setdefault(user_id, []).append(now)
        if status is ErasureStatus.OK:
            self._ok.setdefault(user_id, []).append(now)
        self._prune_limits(now)

    def _prune_limits(self, now: float) -> None:
        for book in (self._ok, self._tries):
            for user_id in list(book):
                book[user_id] = [stamp for stamp in book[user_id] if now - stamp < RATE_WINDOW_S]
                if not book[user_id]:
                    del book[user_id]
        self._global_runs = [stamp for stamp in self._global_runs if now - stamp < RATE_WINDOW_S]

    # ------------------------------------------------------------------ passos 1 a 6

    async def _run(
        self, user_id: int, steps: Optional[frozenset[str]] = None
    ) -> tuple[_Snapshot, ErasureReport, frozenset[str]]:
        """Os passos 1 a 6; ``steps`` limita aos que uma pendência ainda pede (``None``: todos, com as impressões da passada 2).

        Devolve também os passos que faltam: os que falharam e os que um erro inesperado deixou sem rodar."""
        wanted = ERASURE_STEPS if steps is None else steps
        snapshot = _Snapshot(secrets.token_bytes(16), {}, ok=False)
        results: dict[str, StoreResult] = {}
        try:
            self.tombstones.mark(user_id)  # passo 1: antes de qualquer outro
            self._newest_ms.pop(user_id, None)
            if steps is None:
                snapshot = await self._snapshot(user_id)
            memory = await self._clear_memory(user_id) if MEMORY_KEY in wanted else StoreResult()
            stores = [store for store in STORES if store.key in wanted]
            step3 = {store.key: await self._erase_store(store, user_id) for store in stores}
            if SAVED_QUEUE_KEY in wanted:
                step3[SAVED_QUEUE_KEY] = await self._erase_queue(user_id)
            for store in stores:
                results[store.key] = await self._verify_store(store, user_id, step3[store.key])
            if SAVED_QUEUE_KEY in wanted:
                results[SAVED_QUEUE_KEY] = await self._verify_queue(user_id, step3[SAVED_QUEUE_KEY])
            if PLAYER_SESSIONS_KEY in wanted:
                results[PLAYER_SESSIONS_KEY] = await self._mark_stored_sessions(user_id)
            if steps is None and not snapshot.ok:  # sem as impressões a passada 2 não confere ``users``
                results[USERS.key] = StoreResult(results[USERS.key].count, ok=False)
            self.tombstones.mark(user_id)  # passo 5: ``erased_at`` passa a ser o FIM da exclusão
            self._clear_caches(user_id)
            if MEMORY_KEY in wanted:
                # RPC e sessões do painel de novo (uma criada durante a execução) e um pedido feito no Discord durante ela
                late = await self._close_connections(user_id)
                self._forget_in_players(user_id)
                results[MEMORY_KEY] = StoreResult(memory.count + late.count, memory.ok and late.ok)
            return snapshot, build_report(results), missing_steps(wanted, results)
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log; ``erase_user`` nunca levanta por erro inesperado
            logger.warning("Apagamento: erro inesperado (%s)", type(exc).__name__)
            self._mark_quietly(user_id)
            return snapshot, ErasureReport(ErasureStatus.PARTIAL, {}, (INTERNAL_KEY,)), missing_steps(wanted, results)

    def _settle_quietly(self) -> None:
        """Um bot que não retoma sessões não chama ninguém: o apagamento confere a subida (S-60)."""
        try:
            settle_boot_erasures(self.pool)
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log; ``erase_user`` nunca levanta
            logger.warning("Apagamento: subida não conferida (%s)", type(exc).__name__)

    def _mark_quietly(self, user_id: int) -> None:
        try:
            self.tombstones.mark(user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Apagamento: sepultura não marcada (%s)", type(exc).__name__)

    async def _snapshot(self, user_id: int) -> _Snapshot:
        salt = secrets.token_bytes(16)
        try:
            doc = await self.pool.database.find_doc(user_id, db_name=USERS.collection, collection=USERS.database)
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Apagamento: documento do usuário não lido para a passada 2 (%s)", type(exc).__name__)
            return _Snapshot(salt, {}, ok=False)
        return _Snapshot(salt, fingerprint(user_id, doc, salt) if doc else {})

    async def _clear_memory(self, user_id: int) -> StoreResult:
        """Passo 2: caches do processo, conexão RPC e sessões do painel (memória e banco). Nunca levanta."""
        popped = sum(
            int(cache.pop(user_id, None) is not None)
            for cache in (self.pool.lastfm_sessions, self.pool.user_prefix_cache)
        )
        self._forget_in_players(user_id)
        closed = await self._close_connections(user_id)
        return StoreResult(popped + closed.count, closed.ok)

    def _forget_in_players(self, user_id: int) -> None:
        """Os pedidos que esperam o DJ e o desfazer da fila, que guarda músicas pedidas por ele."""
        if (control := getattr(self.pool, "player_control", None)) is not None:
            control.forget_user(user_id)

    async def _close_connections(self, user_id: int) -> StoreResult:
        """Fecha a conexão RPC e revoga as sessões do painel do membro (memória e banco, C2). Nunca levanta; uma falha vira
        ``ok=False`` (o delete das sessões guardadas que não se confirma também: apagamento parcial)."""
        count, ok = 0, True
        for close in (self._close_rpc_counted, self._destroy_panel_sessions):
            try:
                count += int(await close(user_id))
            except (
                UserCleanupError
            ) as exc:  # as sessões caíram (contam); só um ouvinte de limpeza falhou: limpeza parcial
                count += exc.destroyed
                logger.warning("Apagamento: memória não limpa por inteiro (%s)", type(exc).__name__)
                ok = False
            except Exception as exc:  # noqa: BLE001
                logger.warning("Apagamento: memória não limpa por inteiro (%s)", type(exc).__name__)
                ok = False
        return StoreResult(count, ok)

    async def _close_rpc_counted(self, user_id: int) -> int:
        return int(self._rpc_closer(user_id))

    async def _destroy_panel_sessions(self, user_id: int) -> int:
        store = getattr(self.pool, "panel_sessions", None)
        if store is None:
            return 0
        return int(await store.revoke_user(str(user_id)))

    def _clear_caches(self, user_id: int) -> None:
        """Passo 5 (e passada 2): de novo os caches que quem leu antes pode ter enchido (o RPC e as sessões ficam em ``_close_connections``)."""
        self.pool.lastfm_sessions.pop(user_id, None)
        self.pool.user_prefix_cache.pop(user_id, None)
        spotify_profile.forget_person(user_id)
        for store in STORES:
            if store.action is StoreAction.DELETE:
                self._database(store).cache.pop(f"{store.database}:{store.collection}:{user_id}", None)

    def _database(self, store: StoreRef) -> Any:
        return self.pool.local_database if store.local else self.pool.database

    # ------------------------------------------------------------------ um armazenamento

    async def _pending_ids(self, store: StoreRef, user_id: int) -> list[str]:
        """Os ids dos documentos que ainda guardam algo do membro (lê do banco: sem cache e sem criar o padrão)."""
        database = self._database(store)
        if store.action is StoreAction.DELETE:
            doc = await database.find_doc(user_id, db_name=store.collection, collection=store.database)
            return [str(user_id)] if doc else []
        found: list[str] = []
        wanted = {
            StoreAction.ANONYMIZE: {"updated_by": str(user_id)},
            StoreAction.DELETE_OWNED: {"owner": str(user_id)},
        }
        async for doc in database.iter_data(
            db_name=store.collection, collection=store.database, filter=wanted.get(store.action)
        ):
            key = str(doc.get("_id", ""))
            if store.action is StoreAction.DELETE_OWNED and doc.get("owner") == str(user_id):
                found.append(key)
                self._note_created(user_id, doc.get("created_at"))
            if store.action is StoreAction.DELETE_MATCHING and custom_favorite_key_matches(key, user_id):
                found.append(key)
            elif store.action is StoreAction.ANONYMIZE and doc.get("updated_by") == str(user_id):
                found.append(key)
        return found

    def _note_created(self, user_id: int, created: Any) -> None:
        if isinstance(created, int) and not isinstance(created, bool):
            self._newest_ms[user_id] = max(created, self._newest_ms.get(user_id, created))

    async def _apply(self, store: StoreRef, user_id: int, ids: list[str]) -> None:
        database = self._database(store)
        if store.action is StoreAction.DELETE:
            await database.delete_data(user_id, db_name=store.collection, collection=store.database)
        elif store.action in (StoreAction.DELETE_MATCHING, StoreAction.DELETE_OWNED):
            await database.delete_many(ids, db_name=store.collection, collection=store.database)
        else:
            failures = 0
            for doc_id in ids:  # tenta todos: uma falha não deixa os demais com o ID do membro
                try:
                    await self._anonymize(store, doc_id, user_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Apagamento: falha em %s ao anonimizar (%s)", store.key, type(exc).__name__)
                    failures += 1
            if failures:
                raise RuntimeError("falha ao anonimizar")

    async def _anonymize(self, store: StoreRef, doc_id: str, user_id: int) -> None:
        """Troca o ``updated_by`` por ``"deleted"`` com compare-and-set em ``rev`` (relê se alguém gravou no meio)."""
        database = self._database(store)
        for _ in range(CAS_ATTEMPTS):
            doc = await database.find_doc(doc_id, db_name=store.collection, collection=store.database)
            if doc is None or doc.get("updated_by") != str(user_id):
                return
            # sem ``rev`` (gravado antes do compare-and-set) vale LEGACY_REV, como em toda leitura; o CAS com 0 casa o documento sem o campo
            rev = stored_rev(doc)
            if not isinstance(rev, int) or isinstance(rev, bool) or rev < 0:
                raise ValueError("rev fora do formato")
            saved = await database.save_doc_cas(
                doc_id,
                {**doc, "updated_by": ANONYMIZED, "rev": rev + 1},
                expected_rev=rev,
                db_name=store.collection,
                collection=store.database,
            )
            if saved:
                return
        raise RuntimeError("compare-and-set não passou")

    async def _erase_store(self, store: StoreRef, user_id: int) -> int:
        """Passo 3. Devolve quantos documentos tinham dado do membro; uma falha vira 0 e a passada 1 decide."""
        try:
            ids = await self._pending_ids(store, user_id)
            await self._apply(store, user_id, ids)
            return len(ids)
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Apagamento: falha em %s no passo 3 (%s)", store.key, type(exc).__name__)
            return 0

    async def _verify_store(self, store: StoreRef, user_id: int, erased: int) -> StoreResult:
        """Passo 4 (passada 1): sobrou documento → apaga de novo, uma vez; sobrou de novo → falha do armazenamento."""
        count = erased
        try:
            left = await self._pending_ids(store, user_id)
            if left:
                await self._apply(store, user_id, left)
                count += len(left)
                if await self._pending_ids(store, user_id):
                    return StoreResult(count, ok=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Apagamento: falha em %s na passada 1 (%s)", store.key, type(exc).__name__)
            return StoreResult(count, ok=False)
        return StoreResult(count)

    # ------------------------------------------------------------------ fila salva (arquivos, §2 linha 23)

    @staticmethod
    async def _queue_call(name: str, user_id: int) -> Any:
        from empiremuse.utils.music import saved_queue  # importação tardia: o pacote de música importa o cliente do bot

        return await asyncio.get_running_loop().run_in_executor(None, getattr(saved_queue, name), user_id)

    async def _erase_queue(self, user_id: int) -> int:
        try:
            return int(await self._queue_call("delete_saved_queues", user_id))
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Apagamento: falha em %s no passo 3 (%s)", SAVED_QUEUE_KEY, type(exc).__name__)
            return 0

    async def _verify_queue(self, user_id: int, erased: int) -> StoreResult:
        """Passada 1: sobrou arquivo → apaga de novo, uma vez; sobrou de novo (ou erro de E/S) → falha do armazenamento."""
        count = erased
        try:
            if await self._queue_call("saved_queue_files", user_id):
                count += int(await self._queue_call("delete_saved_queues", user_id))
                if await self._queue_call("saved_queue_files", user_id):
                    return StoreResult(count, ok=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Apagamento: falha em %s na passada 1 (%s)", SAVED_QUEUE_KEY, type(exc).__name__)
            return StoreResult(count, ok=False)
        return StoreResult(count)

    # ------------------------------------------------------------------ sessões do player gravadas (S-59)

    async def _mark_stored_sessions(self, user_id: int) -> StoreResult:
        """As faixas dele nas sessões gravadas ganham a marca (também as que a subida não retomou): os arquivos de todo bot com pasta no
        disco, esteja no pool ou não, e a cópia no MongoDB dos bots do pool. Um bot que falhou ao subir não tem banco conhecido: com sessões
        no MongoDB o passo fica parcial (S-63). Falha de um bot vira ``ok=False``; os outros seguem."""
        # importação tardia: o cog importa o cliente do bot
        from empiremuse.cogs.player_resume import forget_in_local_sessions, forget_in_mongo_sessions

        count, ok = 0, True
        try:
            on_disk = await asyncio.get_running_loop().run_in_executor(None, session_store.stored_bot_ids)
        except OSError as exc:
            logger.warning("Apagamento: falha em %s no passo 3 (%s)", PLAYER_SESSIONS_KEY, type(exc).__name__)
            on_disk, ok = [], False
        jobs = [partial(forget_in_local_sessions, self.pool, bot_id, user_id) for bot_id in on_disk]
        jobs += [
            partial(forget_in_mongo_sessions, bot, user_id)
            for bot in self.pool.get_all_bots()
            if bot.config.get("MONGO")
        ]
        for job in jobs:
            try:
                count += await job()
            except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
                logger.warning("Apagamento: falha em %s no passo 3 (%s)", PLAYER_SESSIONS_KEY, type(exc).__name__)
                ok = False
        if getattr(self.pool, "failed_bots", None) and (getattr(self.pool, "config", None) or {}).get("MONGO"):
            logger.warning("Apagamento: %s parcial no passo 3 (bot sem subir)", PLAYER_SESSIONS_KEY)
            ok = False
        return StoreResult(count, ok)

    # ------------------------------------------------------------------ auditoria

    @staticmethod
    def _audit(
        user_id: int,
        source: str,
        report: ErasureReport,
        owner_id: Optional[int],
        grant_id: Optional[str],
        duration_ms: int,
    ) -> None:
        """Passo 6: só origem, usuário, estado e contagens (nenhum valor apagado). O ID é registro de segurança (retenção do log).

        WARNING, como a trilha de auditoria do dono (sai mesmo com o log desligado), com os argumentos separados do texto fixo.
        """
        text, args = "erasure source=%s user=%s status=%s %s", [source, user_id, report.status.value, ""]
        args[3] = " ".join(f"{key}={value}" for key, value in report.counts.items())
        if report.failed:
            text, args = text + " failed=%s", [*args, ",".join(report.failed)]
        if source == "owner":
            text, args = text + " owner=%s grant=%s", [*args, owner_id, grant_id]
        text, args = text + " duration_ms=%d", [*args, duration_ms]
        # ``empiremuse_emit``: o agregador de logs junta WARNING de mesmo template; sem isto a 2ª execução em 60 s perderia ID, estado e contagens
        logger.warning(text, *args, extra={"empiremuse_emit": True})

    # ------------------------------------------------------------------ passada 2

    def _schedule_recheck(self, user_id: int, snapshot: _Snapshot) -> None:
        # ainda com o lock: nada novo do membro foi gravado antes disto. Depois do fim do apagamento anterior, mesmo com o relógio de
        # volta: senão uma playlist feita entre os dois, gravada de volta atrasada, passaria pela passada 2 deste
        # e nunca abaixo do ``created_at`` mais novo apagado: com o relógio de volta, o que voltar atrasado ainda fica abaixo do corte
        erased_ms = max(
            self.tombstones.not_before(user_id, int(self._wall_clock() * 1000)),
            self._newest_ms.pop(user_id, 0),
        )
        self.tombstones.ended(
            user_id, erased_ms
        )  # o que for gravado depois fica acima desta hora, mesmo com o relógio de volta
        task = asyncio.get_running_loop().create_task(self._recheck(user_id, snapshot, erased_ms))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_rechecks(self) -> None:
        """Espera as passadas 2 agendadas (testes e encerramento ordenado)."""
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _recheck(self, user_id: int, snapshot: _Snapshot, erased_ms: int) -> None:
        try:
            await self._sleep(ERASE_RECHECK_S)
            async with self.pool.user_locks.lock(user_id):
                await self._guarded("scrobbles", self._recheck_scrobbles(user_id))
                await self._guarded("users", self._recheck_users(user_id, snapshot))
                for store in OWNED:
                    await self._guarded(store.key, self._recheck_owned(store, user_id, erased_ms))
                self._clear_caches(user_id)
                await self._guarded("rpc", self._close_again(user_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("ERASE-RECHECK falhou (%s)", type(exc).__name__)

    async def _close_again(self, user_id: int) -> None:
        """Passada 2: uma conexão RPC aberta depois do passo 5 também cai."""
        self._rpc_closer(user_id)

    @staticmethod
    async def _guarded(label: str, work: Awaitable[Any]) -> None:
        try:
            await work
        except Exception as exc:  # noqa: BLE001 - não muda o relatório já entregue
            logger.warning("ERASE-RECHECK %s falhou (%s)", label, type(exc).__name__)

    async def _recheck_scrobbles(self, user_id: int) -> None:
        """Só escritor de fundo grava em ``scrobbles.users`` e a sepultura o bloqueia: conteúdo ali é ressurreição."""
        local = self.pool.local_database
        doc = await local.find_doc(user_id, db_name=SCROBBLES.collection, collection=SCROBBLES.database)
        if doc and doc.get("tracks"):
            await local.delete_data(user_id, db_name=SCROBBLES.collection, collection=SCROBBLES.database)

    async def _recheck_owned(self, store: StoreRef, user_id: int, erased_ms: int) -> None:
        """Só sai o que uma gravação atrasada trouxe de volta; o que o membro criou depois do apagamento é uso novo e fica."""
        database = self._database(store)
        late = [
            str(doc["_id"])
            async for doc in database.iter_data(
                db_name=store.collection, collection=store.database, filter={"owner": str(user_id)}
            )
            if doc.get("owner") == str(user_id) and written_before(doc, erased_ms)
        ]
        await database.delete_many(late, db_name=store.collection, collection=store.database)

    async def _recheck_users(self, user_id: int, snapshot: _Snapshot) -> None:
        """Campo com valor idêntico ao apagado volta ao padrão; valor diferente é uso novo e fica; sobrou só o padrão → apaga o documento."""
        if not snapshot.prints:
            return
        database = self.pool.database
        doc = await database.find_doc(user_id, db_name=USERS.collection, collection=USERS.database)
        if not doc:
            return
        paths = resurrected_paths(user_id, doc, snapshot.prints, snapshot.salt)
        if not paths:
            return
        cleaned = reset_to_default(doc, paths)
        if only_defaults(cleaned):
            await database.delete_data(user_id, db_name=USERS.collection, collection=USERS.database)
        else:
            await database.update_data(user_id, cleaned, db_name=USERS.collection, collection=USERS.database)
