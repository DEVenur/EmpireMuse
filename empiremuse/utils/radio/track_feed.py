"""O que as listas de músicas da rádio personalizada têm em comum, venham do Deezer (gêneros) ou do Last.fm (artistas): balde, corpo limitado e cache.

- **Taxa:** cada fonte tem um balde PRÓPRIO do processo, de 1 requisição por segundo com rajada de 3.
- **Cache** em ``global.radio_hits`` (``_id`` = ``"<fonte>:<lista>:<argumento>"``): vale 24 h; se a fonte falhar, a última lista boa serve até 7 d. As listas
  da regra anterior ficaram em ``radio_lastfm`` e não são lidas. Só o que se mostra, se toca e ordena é guardado.
- **Corpo** cortado em 512 KiB. A URL pode trazer a chave da API, então NADA daqui loga a mensagem de uma exceção: só o tipo (R-12).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple
from weakref import WeakValueDictionary

import aiohttp

from empiremuse.rules.radio_shuffle import Track
from empiremuse.utils.radio.directory import TokenBucket
from empiremuse.utils.radio.premium import GLOBAL_DB
from empiremuse.utils.turns import Turn, Turns

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logger = logging.getLogger(__name__)

CACHE_DB = "radio_hits"  # nome da coleção
RATE_PER_S = 1.0
BURST = 3.0
MAX_BODY = 512 * 1024
REQUEST_TIMEOUT_S = 10
FRESH_S = 24 * 3600
STALE_S = 7 * 24 * 3600
TEXT_LIMIT = 100
BUCKET_WAIT_S = 30.0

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
    source = ""  # o nome no log
    unavailable: type[FeedUnavailable] = FeedUnavailable
    busy: type[FeedUnavailable] = FeedUnavailable  # a vez no balde não chegou a tempo

    def __init__(
        self,
        pool: BotPool,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.pool = pool
        self._clock, self._sleep, self._monotonic = clock, sleep, monotonic
        self._turns = Turns(TokenBucket(RATE_PER_S, BURST, clock=monotonic), sleep=sleep, monotonic=monotonic)
        self._loading: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def _take(self, turn: Turn = Turn.REFRESH, wait_s: float = BUCKET_WAIT_S) -> None:
        """Espera a vez no balde (1/s, rajada 3); passar de ``wait_s`` é a fonte "fora" para quem chamou."""
        if not await self._turns.take(turn, wait_s):
            raise self.busy

    async def _get_json(self, url: str, query: Mapping[str, str]) -> Mapping[str, Any]:
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, params=query, allow_redirects=False) as response:
                    if response.status >= 500 or response.status == 429 or 300 <= response.status < 400:
                        raise self.unavailable
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(16384):
                        body.extend(chunk)
                        if len(body) > MAX_BODY:
                            raise self.unavailable
            data = json.loads(bytes(body))
        except FeedUnavailable:
            raise
        except (
            aiohttp.ClientError,
            TimeoutError,
            ValueError,
            RecursionError,
        ) as error:  # "[" × 100 000 estoura a recursão
            logger.warning(
                "%s não respondeu (%s)", self.source, type(error).__name__
            )  # a mensagem traz a URL, que pode ter a chave (R-12)
            raise self.unavailable from None
        if not isinstance(data, Mapping):
            raise self.unavailable
        return data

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
        """A lista ``key``, do cache ou de ``load``. Rádios que pedem a mesma lista ao mesmo tempo (a subida do bot) esperam uma requisição só."""
        lock = self._loading.setdefault(key, asyncio.Lock())
        async with lock:
            stored = await self._cached(key)
            if (fresh := self._entry(stored, FRESH_S)) is not None:
                return fresh
            try:
                listed = await load()
            except FeedUnavailable:
                if (stale := self._entry(stored, STALE_S)) is not None:
                    return stale._replace(stale=True)  # a fonte falhou: a última lista boa (até 7 d) segue tocando
                raise
            await self._store(
                key, {"tracks": listed.rows, "fetched_at": self._clock(), "unknown": listed.unknown}, stored
            )
            return listed
