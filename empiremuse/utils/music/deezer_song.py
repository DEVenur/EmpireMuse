"""De um nome para uma música: capa, link, duração e a gravação certa, pela busca pública do Deezer.

As recomendações só têm nomes. Daqui saem também o id de um artista e as músicas próximas dele. A resposta fica em memória para o bot inteiro; a taxa e
o descanso são da porta única (``utils/deezer_gate.py``).
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple
from weakref import WeakValueDictionary

from cachetools import TLRUCache

from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import NAME_MAX, artist_key, same_song
from empiremuse.rules.text import clean_title
from empiremuse.rules.urls import clean_url
from empiremuse.utils.deezer_gate import DeezerGate, most_known_artist
from empiremuse.utils.turns import Turn

NAMES_MAX = 5000
FOUND_FOR_S = 24 * 3600
MISSING_FOR_S = 6 * 3600
RESULTS = 10
ARTISTS = 5
RADIO_LIMIT = 40
TITLE_MAX = 200
DURATION_MAX_S = 24 * 3600

_QUERY_BREAKERS = re.compile(r'[":\x00-\x1f\x7f]+')  # fariam do nome um campo da busca
_ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}")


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
    found: Any | None  # a música, ou o id do artista; ``None``: o Deezer respondeu e não tem


def _memory(size: int, clock: Callable[[], float]) -> TLRUCache:
    return TLRUCache(
        size,
        ttu=lambda _key, kept, now: now + (MISSING_FOR_S if kept.found is None else FOUND_FOR_S),
        timer=clock,
    )


def _plain(text: str) -> str:
    """Um nome que não vira campo da busca (``artist:"x"``)."""
    return " ".join(_QUERY_BREAKERS.sub(" ", text[:NAME_MAX]).split())


def _song_id(song: Track) -> tuple[str, str]:
    return artist_key(song.artist), song.title.casefold()


class DeezerSongs:
    def __init__(self, gate: DeezerGate, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._gate = gate
        self._songs, self._artists = _memory(NAMES_MAX, clock), _memory(NAMES_MAX, clock)
        self._searching: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

    def forget_all(self) -> None:
        self._songs.clear()
        self._artists.clear()

    # ------------------------------------------------------------------ músicas

    def known(self, song: Track) -> DeezerSong | None:
        """A música que já está na memória, sem perguntar nada."""
        kept = self._songs.get(_song_id(song))
        return kept.found if kept else None

    async def find(self, song: Track, turn: Turn, wait_s: float) -> DeezerSong | None:
        """A mesma música no Deezer (mesmo artista, título e gravação), ou ``None`` se ele não a tem. ``DeezerDown``: não deu para saber."""
        key = _song_id(song)
        async with self._searching.setdefault(key, asyncio.Lock()):
            kept = self._songs.get(key)
            if kept is None:
                kept = self._songs[key] = _Kept(await self._search(song, turn, wait_s))
        return kept.found

    async def _search(self, song: Track, turn: Turn, wait_s: float) -> DeezerSong | None:
        """A busca simples acha o que a por campos (``artist:"x" track:"y"``) perdia: 4 de 32 sucessos. Quem confirma é ``same_song``."""
        query = {"q": f"{_plain(song.artist)} {_plain(song.title)}", "limit": RESULTS}
        rows = [row for row, _ in _songs_of(await self._gate.ask("search", query, turn, wait_s))]
        for row in rows:
            if artist_key(row.artist) == artist_key(song.artist):
                self.know_artist(song.artist, row.artist_id)
                break
        return next((row for row in rows if same_song(song, row.names)), None)

    # ------------------------------------------------------------------ artistas

    def know_artist(self, name: str, artist_id: int) -> None:
        self._artists[artist_key(name)] = _Kept(artist_id)

    def known_artist(self, name: str) -> int | None:
        kept = self._artists.get(artist_key(name))
        return kept.found if kept else None

    async def artist_of(self, song: Track, turn: Turn, wait_s: float) -> int | None:
        """O id do artista de ``song``, ou ``None`` se o Deezer não o tem. Vem do que já se sabe, da busca da música (serve outra gravação: "Infiel" só
        existe ao vivo) ou da busca do artista."""
        key = artist_key(song.artist)
        if key not in self._artists and (found := await self.find(song, turn, wait_s)) is not None:
            self.know_artist(song.artist, found.artist_id)
        async with self._searching.setdefault((key, ""), asyncio.Lock()):
            if key not in self._artists:
                params = {"q": _plain(song.artist), "limit": ARTISTS}
                rows = (await self._gate.ask("search/artist", params, turn, wait_s)).get("data")
                self._artists[key] = _Kept(most_known_artist(rows if isinstance(rows, list) else [], song.artist))
        return self.known_artist(song.artist)

    async def radio(self, artist_id: int, turn: Turn, wait_s: float) -> list[tuple[DeezerSong, int]]:
        """As músicas do artista e dos próximos dele, com o quanto cada uma é conhecida (``rank``). Ficam na memória: tocar uma não pede busca."""
        found = _songs_of(await self._gate.ask(f"artist/{artist_id}/radio", {"limit": RADIO_LIMIT}, turn, wait_s))
        for song, _ in found:
            self._songs[_song_id(song.names)] = _Kept(song)
            self.know_artist(song.artist, song.artist_id)
        return found


def _songs_of(data: Mapping[str, Any]) -> list[tuple[DeezerSong, int]]:
    rows = data.get("data")
    return [
        (song, _whole(row.get("rank")))
        for row in (rows if isinstance(rows, list) else [])
        if (song := read_song(row)) is not None
    ]
