"""As músicas mais ouvidas de um artista no Last.fm (``artist.getTopTracks``), para as estações de artistas da rádio personalizada (item 8, R5, contrato §4).

Quem junta os artistas de uma estação, e pergunta ao Deezer o que daqui não veio, é ``artist_hits.py``. O balde é separado do scrobble (os
termos do Last.fm proíbem chamadas contínuas várias vezes por segundo). Cache, corpo e log: ``track_feed.py``.

**Desligado:** com a conta recusada (``ACCOUNT_ERRORS``; desde 2026-12-01 o Last.fm recusa toda leitura sem conta paga) nada é perguntado por
``OFF_S``; depois, a próxima pergunta de verdade é o teste. Fica só na memória: um reinício pergunta uma vez. O scrobble não passa por aqui.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

from empiremuse.rules.radio_hits import Hit
from empiremuse.rules.radio_station import normalize_name
from empiremuse.rules.text import clean_title
from empiremuse.utils.radio.track_feed import TEXT_LIMIT, FeedUnavailable, Listed, Row, TrackFeed

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logger = logging.getLogger(__name__)

LASTFM_URL = "https://ws.audioscrobbler.com/2.0/"
ARTIST_LIMIT = 40  # pedidas por artista: sobra para tirar as versões repetidas
ERROR_NOT_FOUND = 6  # "The artist you supplied could not be found"
ACCOUNT_ERRORS = (10, 26, 33)  # chave inválida, chave suspensa, conta sem acesso: perguntar de novo não adianta
OFF_S = 6 * 3600
PROBE_S = 60  # enquanto o teste não responde, os outros seguem sem o Last.fm

Fetch = Callable[[dict[str, str]], Awaitable[Mapping[str, Any]]]


class LastFmUnavailable(FeedUnavailable):
    pass


class LastFmMissing(LastFmUnavailable):
    """Sem ``LASTFM_KEY``."""


class ArtistNotFound(Exception):
    pass


def _parse(items: object) -> list[Row]:
    """Os pares ``[artista, título]`` válidos de uma lista do Last.fm; o que não tem forma de faixa é ignorado."""
    found: list[Row] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping):
            continue
        artist = item.get("artist")
        name = clean_title(artist.get("name") if isinstance(artist, Mapping) else artist, 1, TEXT_LIMIT)
        title = clean_title(item.get("name"), 1, TEXT_LIMIT)
        if name and title:
            found.append([name, title])
    return found


class LastFmFeed(TrackFeed):
    source = "Last.fm"
    unavailable = LastFmUnavailable

    def __init__(self, pool: BotPool, *, fetch: Fetch | None = None, **clocks: Any) -> None:
        super().__init__(pool, **clocks)
        self._fetch = fetch or self._http_json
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
        return await self._get_json(LASTFM_URL, {**params, "api_key": self._api_key(), "format": "json"})

    async def _call(self, params: dict[str, str]) -> Mapping[str, Any]:
        self._refuse_if_off()
        await self._take()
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
