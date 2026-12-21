"""As músicas mais ouvidas de um artista no Last.fm (``artist.getTopTracks``), para as estações de artistas da rádio personalizada (item 8, R5, contrato §4),
e as parecidas com uma música (``track.getSimilar``), para o autoplay.

Quem junta os artistas de uma estação, e pergunta ao Deezer o que daqui não veio, é ``artist_hits.py``. O balde é separado do scrobble (os
termos do Last.fm proíbem chamadas contínuas várias vezes por segundo): 1 por segundo, rajada de 3, na ordem de ``Turn``. Cache: ``track_feed.py``.

**Desligado:** com a conta recusada (``ACCOUNT_ERRORS``; desde 2026-12-01 o Last.fm recusa toda leitura sem conta paga) nada é perguntado por
``OFF_S``; depois, a próxima pergunta de verdade é o teste. Fica só na memória: um reinício pergunta uma vez. O scrobble não passa por aqui.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

import aiohttp

from empiremuse.rules.group_taste import Similar
from empiremuse.rules.radio_hits import Hit
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.radio_station import normalize_name
from empiremuse.rules.text import clean_title
from empiremuse.utils.bounded_json import read_json
from empiremuse.utils.radio.track_feed import TEXT_LIMIT, FeedUnavailable, Listed, Row, TrackFeed
from empiremuse.utils.turns import TokenBucket, Turn, Turns

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logger = logging.getLogger(__name__)

LASTFM_URL = "https://ws.audioscrobbler.com/2.0/"
RATE_PER_S = 1.0
BURST = 3.0
BUCKET_WAIT_S = 30.0
REQUEST_TIMEOUT_S = 10
ARTIST_LIMIT = 40  # pedidas por artista: sobra para tirar as versões repetidas
SIMILAR_LIMIT = 30
ERROR_NOT_FOUND = 6  # "The artist you supplied could not be found" e "Track not found"
ACCOUNT_ERRORS = (10, 26, 33)  # chave inválida, chave suspensa, conta sem acesso: perguntar de novo não adianta
OFF_S = 6 * 3600
PROBE_S = 60  # enquanto o teste não responde, os outros seguem sem o Last.fm

Fetch = Callable[[dict[str, str]], Awaitable[Mapping[str, Any]]]


class LastFmUnavailable(FeedUnavailable):
    pass


class LastFmMissing(LastFmUnavailable):
    """Sem ``LASTFM_KEY``."""


class LastFmBusy(LastFmUnavailable):
    """A vez no balde não chegou a tempo: nada foi perguntado ao Last.fm."""


class ArtistNotFound(Exception):
    pass


def _names(item: Mapping[str, Any]) -> tuple[str, str] | None:
    """O artista e o título de uma faixa do Last.fm, limpos."""
    artist = item.get("artist")
    name = clean_title(artist.get("name") if isinstance(artist, Mapping) else artist, 1, TEXT_LIMIT)
    title = clean_title(item.get("name"), 1, TEXT_LIMIT)
    return (name, title) if name and title else None


def _amount(value: object) -> float:
    """Um número do Last.fm, que às vezes vem como texto; o que não for um número de verdade vale 0."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return 0.0
    try:
        number = float(value)
    except ValueError, OverflowError:
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def _parse_similar(items: object) -> list[Similar]:
    rows = [item for item in items if isinstance(item, Mapping)] if isinstance(items, list) else []
    return [
        Similar(Track(*names), _amount(item.get("match")), int(_amount(item.get("playcount"))))
        for item in rows
        if (names := _names(item))
    ]


def _parse(items: object) -> list[Row]:
    """Os pares ``[artista, título]`` válidos de uma lista do Last.fm; o que não tem forma de faixa é ignorado."""
    found: list[Row] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping):
            continue
        if names := _names(item):
            found.append(list(names))
    return found


class LastFmFeed(TrackFeed):
    def __init__(
        self,
        pool: BotPool,
        *,
        fetch: Fetch | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(pool, clock=clock)
        self._fetch = fetch or self._http_json
        self._monotonic = monotonic
        self._turns = Turns(TokenBucket(RATE_PER_S, BURST, clock=monotonic), sleep=sleep, monotonic=monotonic)
        self._off = False
        self._off_until = 0.0

    @property
    def configured(self) -> bool:
        client = getattr(self.pool, "last_fm", None)
        return bool(client is not None and getattr(client, "api_key", ""))

    def _api_key(self) -> str:
        client = getattr(self.pool, "last_fm", None)
        key = getattr(client, "api_key", "") if client is not None else ""
        if not key:
            raise LastFmMissing
        return str(key)

    async def _http_json(self, params: dict[str, str]) -> Mapping[str, Any]:
        query = {**params, "api_key": self._api_key(), "format": "json"}
        try:
            data = await read_json(LASTFM_URL, query, REQUEST_TIMEOUT_S)
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            logger.warning(
                "Last.fm não respondeu (%s)", type(error).__name__
            )  # a mensagem traz a URL, com a chave (R-12)
            raise LastFmUnavailable from None
        if not isinstance(data, Mapping):
            raise LastFmUnavailable
        return data

    async def _call(
        self, params: dict[str, str], turn: Turn = Turn.REFRESH, wait_s: float = BUCKET_WAIT_S
    ) -> Mapping[str, Any]:
        self._refuse_if_off()
        if not await self._turns.take(turn, wait_s):
            raise LastFmBusy
        self._refuse_if_off()  # outra pergunta pode ter achado a conta recusada durante a espera
        if self._off:
            self._off_until = self._monotonic() + PROBE_S
        data = await self._fetch(params)
        error = data.get("error")
        if error in ACCOUNT_ERRORS:
            self._turn_off(error)
            raise LastFmUnavailable
        if error is not None and error != ERROR_NOT_FOUND:
            raise LastFmUnavailable
        self._turn_on()
        if error == ERROR_NOT_FOUND:
            raise ArtistNotFound
        return data

    def _refuse_if_off(self) -> None:
        if self._off and self._monotonic() < self._off_until:
            raise LastFmUnavailable

    def _turn_off(self, error: object) -> None:
        if not self._off:
            logger.warning(
                "Last.fm desligado: a conta foi recusada (erro %s); nova tentativa a cada %d h", error, OFF_S // 3600
            )
        self._off, self._off_until = True, self._monotonic() + OFF_S

    def _turn_on(self) -> None:
        if self._off:
            logger.info("Last.fm ligado de novo")
        self._off = False

    async def similar_tracks(self, song: Track, turn: Turn, wait_s: float) -> list[Similar]:
        """As músicas parecidas com ``song``; vazia se o Last.fm não a conhece. Sem cache: quem guarda é ``SimilarSongs``."""
        if not self.configured:
            raise LastFmMissing
        params = {"method": "track.getsimilar", "artist": song.artist, "track": song.title}
        try:
            data = await self._call({**params, "limit": str(SIMILAR_LIMIT), "autocorrect": "1"}, turn, wait_s)
        except ArtistNotFound:
            return []
        found = data.get("similartracks")
        if not isinstance(found, Mapping):  # 200 sem a lista não é "nada parecido"
            raise LastFmUnavailable
        return _parse_similar(found.get("track"))

    async def artist_hits(self, artist: str) -> tuple[list[Hit], Listed]:
        """``(músicas, lista)``, da mais ouvida para a menos: artista que o Last.fm não conhece é lista vazia e ``unknown`` (nunca erro).

        A nota é o lugar na lista DO artista: numa estação com um artista grande e um pequeno, os sucessos dos dois pesam igual."""
        if not self.configured:
            raise LastFmMissing

        async def load() -> Listed:
            try:
                data = await self._call(
                    {"method": "artist.gettoptracks", "artist": artist, "limit": str(ARTIST_LIMIT), "autocorrect": "1"}
                )
            except ArtistNotFound:
                return Listed([], unknown=True)
            top = data.get("toptracks")
            if not isinstance(top, Mapping):  # 200 sem a lista não é um artista sem músicas: a última lista boa fica
                raise LastFmUnavailable
            return Listed(_parse(top.get("track")))

        listed = await self._rows(f"lastfm:artist:{normalize_name(artist)}", load)
        rows = [row for row in listed.rows if len(row) == 2]
        return [Hit(0, str(row[0]), str(row[1]), -place) for place, row in enumerate(rows)], listed
