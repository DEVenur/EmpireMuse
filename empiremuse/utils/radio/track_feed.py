"""O que as listas de músicas da rádio personalizada têm em comum, venham do Deezer (gêneros e artistas) ou do Last.fm (artistas): o cache.

- **Cache** em ``global.radio_hits`` (``_id`` = ``"<fonte>:<lista>:<argumento>"``): vale 24 h; se a fonte falhar, a última lista boa serve até 7 d. As listas
  da regra anterior ficaram em ``radio_lastfm`` e não são lidas. Só o que se mostra, se toca e ordena é guardado.
- **Log:** a URL pode trazer a chave da API, então NADA daqui loga a mensagem de uma exceção: só o tipo (R-12).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

from empiremuse.rules.radio_shuffle import Track
from empiremuse.utils.radio.premium import GLOBAL_DB

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logger = logging.getLogger(__name__)

CACHE_DB = "radio_hits"  # nome da coleção
FRESH_S = 24 * 3600
STALE_S = 7 * 24 * 3600
TEXT_LIMIT = 100

Row = list[Any]  # uma música como o cache a guarda (listas e números, sem objetos)


class Listed(NamedTuple):
    """Uma lista da fonte. ``unknown``: ela não conhece o artista. ``stale``: a fonte falhou agora, e esta é a última lista boa."""

    rows: list[Row]
    unknown: bool = False
    stale: bool = False


class FeedUnavailable(Exception):
    """A fonte não respondeu (rede, limite, corpo grande ou inválido) e não há lista velha para usar."""


@dataclass(frozen=True)
class FeedResult:
    tracks: list[Track]  # da mais para a menos popular
    unknown: tuple[str, ...] = ()  # artistas que a fonte não conhece (⚠️ nas duas telas)
    complete: bool = True  # falso = alguma lista não veio agora (o pool está menor, ou com a lista velha)


class TrackFeed:
    def __init__(self, pool: BotPool, *, clock: Callable[[], float] = time.time) -> None:
        self.pool = pool
        self._clock = clock
        self._closed = False
        self._loading: dict[str, asyncio.Task[Listed]] = {}  # a consulta em curso de cada lista

    # ------------------------------------------------------------------ cache

    async def _cached(self, key: str) -> dict[str, Any] | None:
        try:
            return await self.pool.database.find_doc(key, db_name=CACHE_DB, collection=GLOBAL_DB)
        except Exception as error:  # noqa: BLE001 - o cache é conveniência: só o tipo vai ao log (R-12)
            logger.warning("Cache das listas da rádio não lido (%s)", type(error).__name__)
            return None

    async def _store(self, key: str, doc: Mapping[str, Any], previous: Mapping[str, Any] | None) -> None:
        rev = previous.get("rev") if previous else None
        try:
            await self.pool.database.save_doc_cas(
                key,
                {**doc, "rev": (rev if isinstance(rev, int) else 0) + 1},
                expected_rev=rev if isinstance(rev, int) else None,
                db_name=CACHE_DB,
                collection=GLOBAL_DB,
            )
        except Exception as error:  # noqa: BLE001
            logger.warning("Cache das listas da rádio não gravado (%s)", type(error).__name__)

    def _entry(self, doc: Mapping[str, Any] | None, max_age: float) -> Listed | None:
        """Uma entrada do cache com no máximo ``max_age`` s, ou ``None``."""
        if not doc:
            return None
        at = doc.get("fetched_at")
        if isinstance(at, bool) or not isinstance(at, int | float) or self._clock() - at > max_age:
            return None
        return Listed([row for row in doc.get("tracks", []) if isinstance(row, list)], bool(doc.get("unknown")))

    async def _rows(self, key: str, load: Callable[[], Awaitable[Listed]]) -> Listed:
        """A lista ``key``, do cache ou de ``load``. Rádios que pedem a mesma lista ao mesmo tempo (a subida do bot) esperam uma requisição só, e
        recebem o mesmo resultado, até a falha; quem pede depois dela tenta de novo. Quem desiste da espera não cancela a consulta dos outros."""
        if self._closed:
            raise FeedUnavailable
        task = self._loading.get(key)
        if task is None:
            task = asyncio.get_running_loop().create_task(self._load_rows(key, load))
            self._loading[key] = task
            task.add_done_callback(lambda done: self._loaded(key, done))
        return await asyncio.shield(task)

    async def close(self) -> None:
        self._closed = True
        tasks = tuple(self._loading.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _loaded(self, key: str, task: asyncio.Task[Listed]) -> None:
        if self._loading.get(key) is task:
            del self._loading[key]
        if not task.cancelled():
            task.exception()  # a falha já foi entregue a quem esperava (ou ninguém esperava mais)

    async def _load_rows(self, key: str, load: Callable[[], Awaitable[Listed]]) -> Listed:
        stored = await self._cached(key)
        if (fresh := self._entry(stored, FRESH_S)) is not None:
            return fresh
        try:
            listed = await load()
        except FeedUnavailable:
            if (stale := self._entry(stored, STALE_S)) is not None:
                return stale._replace(stale=True)  # a fonte falhou: a última lista boa (até 7 d) segue tocando
            raise
        await self._store(key, {"tracks": listed.rows, "fetched_at": self._clock(), "unknown": listed.unknown}, stored)
        return listed
