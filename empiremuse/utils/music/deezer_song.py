"""De um nome para uma música: capa, link, duração e a gravação certa, pela busca pública do Deezer.

As recomendações só têm nomes. A resposta fica em memória para o bot inteiro, e o orçamento é um só: 5 buscas por segundo, 4 ao mesmo tempo, na
ordem de ``Turn``. O log leva só o tipo da falha.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, NamedTuple
from weakref import WeakValueDictionary

import aiohttp
from cachetools import TLRUCache

from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import NAME_MAX, artist_key, same_song
from empiremuse.rules.text import clean_title
from empiremuse.rules.urls import clean_url
from empiremuse.utils.radio.directory import TokenBucket
from empiremuse.utils.turns import Turn, Turns

logger = logging.getLogger(__name__)

NAMES_MAX = 5000
FOUND_FOR_S = 24 * 3600
MISSING_FOR_S = 6 * 3600
SEARCHES_PER_S = 5.0
AT_ONCE = 4
SEARCH_S = 5.0
RESULTS = 5
REST_S = 60  # sem perguntar depois de um erro do Deezer
ERROR_QUOTA, ERROR_BUSY = 4, 700
TITLE_MAX = 200
DURATION_MAX_S = 24 * 3600

_QUERY_BREAKERS = re.compile(r'["\x00-\x1f\x7f]+')  # fechariam o campo da busca
_ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}")

Request = Callable[[str, dict[str, Any]], Awaitable[Any]]


class DeezerDown(Exception):
    """O Deezer falhou, está em descanso ou a vez não chegou: não se sabe se a música existe."""


class DeezerSong(NamedTuple):
    id: str
    artist_id: int
    artist: str
    title: str
    duration_ms: int
    link: str
    cover: str
    isrc: str | None

    @property
    def names(self) -> Track:
        return Track(self.artist, self.title, self.duration_ms)


def _whole(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def read_song(row: object) -> DeezerSong | None:
    """Uma faixa da resposta do Deezer, ou ``None`` se não tem a forma esperada."""
    artist = row.get("artist") if isinstance(row, Mapping) else None
    if not isinstance(row, Mapping) or not isinstance(artist, Mapping):
        return None
    song_id, artist_id, album = _whole(row.get("id")), _whole(artist.get("id")), row.get("album")
    name, title = clean_title(artist.get("name"), 1, TITLE_MAX), clean_title(row.get("title"), 1, TITLE_MAX)
    if not (song_id and artist_id and name and title):
        return None
    seconds, isrc = _whole(row.get("duration")), row.get("isrc")
    return DeezerSong(
        id=str(song_id),
        artist_id=artist_id,
        artist=name,
        title=title,
        duration_ms=seconds * 1000 if seconds <= DURATION_MAX_S else 0,
        link=f"https://www.deezer.com/track/{song_id}",
        cover=clean_url(album.get("cover_big") if isinstance(album, Mapping) else None) or "",
        isrc=isrc if isinstance(isrc, str) and _ISRC.fullmatch(isrc) else None,
    )


class _Kept(NamedTuple):
    song: DeezerSong | None


class DeezerSongs:
    def __init__(
        self,
        request: Request,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._request, self._clock = request, clock
        self._turns = Turns(TokenBucket(SEARCHES_PER_S, SEARCHES_PER_S, clock=clock), sleep=sleep, monotonic=clock)
        self._slots = asyncio.Semaphore(AT_ONCE)
        self._kept: TLRUCache = TLRUCache(
            NAMES_MAX,
            ttu=lambda _key, kept, now: now + (FOUND_FOR_S if kept.song else MISSING_FOR_S),
            timer=clock,
        )
        self._searching: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._rest_until = 0.0

    def forget_all(self) -> None:
        self._kept.clear()

    async def find(self, song: Track, turn: Turn, wait_s: float) -> DeezerSong | None:
        """A mesma música no Deezer (mesmo artista, título e gravação), ou ``None`` se ele não a tem. ``DeezerDown``: não deu para saber."""
        key = (artist_key(song.artist), song.title.casefold())
        async with self._searching.setdefault(key, asyncio.Lock()):
            kept = self._kept.get(key)
            if kept is None:
                kept = _Kept(await self._search(song, turn, wait_s))
                self._kept[key] = kept
        return kept.song

    async def _search(self, song: Track, turn: Turn, wait_s: float) -> DeezerSong | None:
        if self._resting() or not await self._turns.take(turn, wait_s):
            raise DeezerDown
        artist, title = (_QUERY_BREAKERS.sub(" ", text[:NAME_MAX]).strip() for text in song[:2])
        async with self._slots:
            if self._resting():
                raise DeezerDown
            data = await self._ask({"q": f'artist:"{artist}" track:"{title}"', "limit": RESULTS})
        rows = data.get("data")
        found = map(read_song, rows if isinstance(rows, list) else [])
        return next((row for row in found if row is not None and same_song(song, row.names)), None)

    def _resting(self) -> bool:
        return self._clock() < self._rest_until

    async def _ask(self, params: dict[str, Any]) -> Mapping[str, Any]:
        try:
            async with asyncio.timeout(SEARCH_S):
                data = await self._request("search", params)
        except aiohttp.ClientResponseError as error:
            raise self._failed(error, rest=error.status >= 500 or error.status == 429) from None
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            raise self._failed(error, rest=True) from None
        if not isinstance(data, Mapping):
            raise DeezerDown
        if error := data.get("error"):
            code = error.get("code") if isinstance(error, Mapping) else None
            raise self._failed(DeezerDown(), rest=code in (ERROR_QUOTA, ERROR_BUSY))
        return data

    def _failed(self, error: Exception, *, rest: bool) -> DeezerDown:
        logger.warning("A busca por nome no Deezer falhou (%s)", type(error).__name__)
        if rest:
            self._rest_until = self._clock() + REST_S
        return DeezerDown()
