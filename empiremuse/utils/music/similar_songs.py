"""As músicas parecidas com uma música, da primeira fonte que tem uma lista: o Last.fm ou, sem ele, o Deezer. Com memória para o bot inteiro.

- **Last.fm:** a lista é da música. Desligado, fora do ar, sem chave, sem vez ou sem a música, a lista vem do Deezer.
- **Deezer:** a lista é do artista (as músicas dele e dos próximos): o lugar nela diz o quanto é parecida, e o ``rank``, o quanto é conhecida.

A lista nunca é de uma pessoa nem de um servidor. Só memória: some no reinício e no ``hardreset``. Quem chama só manda música que pode ser contada para
fora (``song_of``). Nada daqui registra nomes.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Hashable
from typing import NamedTuple

from cachetools import TLRUCache

from empiremuse.rules.group_taste import DEEZER, DEEZER_UNHEARD, SimilarList, by_place
from empiremuse.rules.radio_hits import fold, wanted_song
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import artist_key
from empiremuse.utils.deezer_gate import DeezerBusy, DeezerDown
from empiremuse.utils.music.deezer_song import DeezerSongs
from empiremuse.utils.radio.lastfm_feed import LastFmBusy, LastFmFeed, LastFmMissing, LastFmUnavailable
from empiremuse.utils.turns import OneAtATime, Turn

SONGS_MAX, ARTISTS_MAX = 2000, 300
KNOWN_FOR_S = 24 * 3600
EMPTY_FOR_S = 6 * 3600
FAILED_FOR_S = 60
LASTFM_ANSWER_S = 3.0  # depois disso a lista vem do Deezer: a tela inteira só tem 10 s
NOTHING = SimilarList((), DEEZER_UNHEARD, DEEZER)


class SimilarUnavailable(Exception):
    """Nenhuma fonte deu uma lista, e o Deezer não chegou a responder: pode ser que exista."""


class _Kept(NamedTuple):
    found: SimilarList | None  # ``None``: a leitura falhou
    for_s: float


def _song_id(song: Track) -> tuple[str, str]:
    """A gravação conta: o Last.fm dá listas diferentes para a versão ao vivo e a de estúdio."""
    return artist_key(song.artist), fold(song.title) or song.title.casefold()


class _Lists:
    """A memória de uma fonte. Duas perguntas iguais ao mesmo tempo fazem uma leitura só."""

    def __init__(self, size: int, clock: Callable[[], float]) -> None:
        self._kept: TLRUCache = TLRUCache(size, ttu=lambda _key, kept, now: now + kept.for_s, timer=clock)
        self._reading = OneAtATime()
        self._cleared = 0  # cada ``clear``: a leitura que começou antes dele não grava depois

    def clear(self) -> None:
        self._cleared += 1
        self._kept.clear()

    def known(self, key: Hashable) -> SimilarList:
        kept = self._kept.get(key)
        return (kept.found if kept else None) or NOTHING

    async def read(
        self, key: Hashable, turn: Turn, wait_s: float, ask: Callable[[], Awaitable[SimilarList | None]]
    ) -> SimilarList | None:
        """A lista ``key``, da memória ou de ``ask``; ``None`` = a fonte falhou há pouco. O que ``ask`` levanta não é lembrado."""
        async with self._reading.reading(key, turn, wait_s):
            kept = self._kept.get(key)
            if kept is None:
                cleared = self._cleared
                found = await ask()
                known_for = FAILED_FOR_S if found is None else KNOWN_FOR_S if found.songs else EMPTY_FOR_S
                kept = _Kept(found, known_for)
                if cleared == self._cleared:
                    self._kept[key] = kept
        return kept.found


class SimilarSongs:
    def __init__(self, lastfm: LastFmFeed, deezer: DeezerSongs, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._lastfm, self._deezer = lastfm, deezer
        self._by_song, self._by_artist = _Lists(SONGS_MAX, clock), _Lists(ARTISTS_MAX, clock)

    def forget_all(self) -> None:
        self._by_song.clear()
        self._by_artist.clear()

    def known(self, song: Track) -> SimilarList:
        """A lista que já está na memória, sem perguntar nada; vazia se não há."""
        found = self._by_song.known(_song_id(song))
        return found if found.songs else self._by_artist.known(self._deezer.known_artist(song.artist))

    async def read(self, song: Track, turn: Turn, wait_s: float) -> SimilarList:
        """A lista de ``song``, vazia se nenhuma fonte a conhece. ``wait_s``: o quanto esperar a vez em cada fonte."""
        found = await self._from_lastfm(song, turn, wait_s)
        return found if found is not None and found.songs else await self._from_deezer(song, turn, wait_s)

    async def _from_lastfm(self, song: Track, turn: Turn, wait_s: float) -> SimilarList | None:
        async def ask() -> SimilarList | None:
            try:
                async with asyncio.timeout(wait_s + LASTFM_ANSWER_S):
                    return SimilarList(await self._lastfm.similar_tracks(song, turn, wait_s))
            except LastFmBusy, LastFmMissing:
                raise  # nada foi perguntado: não é uma falha a lembrar
            except LastFmUnavailable, TimeoutError:
                return None

        try:
            return await self._by_song.read(_song_id(song), turn, wait_s, ask)
        except LastFmUnavailable, TimeoutError:
            return None

    async def _from_deezer(self, song: Track, turn: Turn, wait_s: float) -> SimilarList:
        try:
            artist_id = await self._deezer.artist_of(song, turn, wait_s)
            if artist_id is None:
                return NOTHING

            async def ask() -> SimilarList | None:
                try:
                    rows = await self._deezer.radio(artist_id, turn, wait_s)
                except DeezerBusy:
                    raise
                except DeezerDown:
                    return None
                near = by_place([(s.names, rank) for s, rank in rows if wanted_song(s.title)])
                return SimilarList(near, DEEZER_UNHEARD, DEEZER)

            found = await self._by_artist.read(artist_id, turn, wait_s, ask)
        except DeezerDown, TimeoutError:
            found = None
        if found is None:
            raise SimilarUnavailable
        return found
