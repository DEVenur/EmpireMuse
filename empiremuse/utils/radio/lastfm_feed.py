"""As músicas mais ouvidas de um artista no Last.fm (``artist.getTopTracks``), para as estações de artistas da rádio personalizada (item 8, R5, contrato §4).

O Last.fm aceita qualquer nome digitado e diz quando não conhece o artista; por isso as estações de artistas continuam nele, e os gêneros vêm do
Deezer (``deezer_feed.py``). O balde é separado do scrobble (os termos do Last.fm proíbem chamadas contínuas várias vezes por segundo). Cache, corpo e
log: ``track_feed.py``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from empiremuse.rules.radio_hits import Hit, artist_share, build_hits
from empiremuse.rules.radio_station import POOL_MAX, normalize_name
from empiremuse.rules.text import clean_title
from empiremuse.utils.radio.track_feed import TEXT_LIMIT, FeedResult, FeedUnavailable, Listed, Row, TrackFeed

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

LASTFM_URL = "https://ws.audioscrobbler.com/2.0/"
ARTIST_LIMIT = 40  # pedidas por artista: sobra para tirar as versões repetidas
ERROR_NOT_FOUND = 6  # "The artist you supplied could not be found"

Fetch = Callable[[dict[str, str]], Awaitable[Mapping[str, Any]]]


class LastFmUnavailable(FeedUnavailable):
    pass


class LastFmMissing(LastFmUnavailable):
    """Sem ``LASTFM_KEY``: as estações de artistas não tocam (as de gênero e de playlist continuam)."""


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
        await self._take()
        data = await self._fetch(params)
        error = data.get("error")
        if error == ERROR_NOT_FOUND:
            raise ArtistNotFound
        if error is not None:
            raise LastFmUnavailable
        return data

    async def artist_hits(self, artist: str) -> tuple[list[Hit], Listed]:
        """``(músicas, lista)``, da mais ouvida para a menos: artista que o Last.fm não conhece é lista vazia e ``unknown`` (nunca erro).

        A nota é o lugar na lista DO artista: numa estação com um artista grande e um pequeno, os sucessos dos dois pesam igual."""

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

    async def artists_tracks(self, artists: Sequence[str]) -> FeedResult:
        """As maiores músicas de cada artista. Um artista que o Last.fm não entregou agora não derruba a estação: vale o resto. Só se NADA veio é que
        ``LastFmUnavailable`` (ou ``LastFmMissing``) sobe."""
        if not self.configured:
            raise LastFmMissing
        hits: list[Hit] = []
        unknown: list[str] = []
        failed, complete = 0, True
        for artist in artists:
            try:
                found, listed = await self.artist_hits(artist)
            except LastFmUnavailable:
                failed += 1
                continue
            hits.extend(found)
            complete = complete and not listed.stale
            if listed.unknown:
                unknown.append(artist)
        if not hits and failed:
            raise LastFmUnavailable
        return FeedResult(
            build_hits(hits, artist_share(len(artists)), POOL_MAX), tuple(unknown), complete=complete and not failed
        )
