"""As músicas parecidas com uma música, pelo Last.fm, com memória para o bot inteiro.

A lista é de uma música, nunca de uma pessoa nem de um servidor. Só memória: some no reinício e no ``hardreset``. Quem chama só manda música que
pode ser contada para fora (``song_of``). Nada daqui registra nomes.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import NamedTuple
from weakref import WeakValueDictionary

from cachetools import TLRUCache

from empiremuse.rules.group_taste import Similar
from empiremuse.rules.radio_hits import fold
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import artist_key
from empiremuse.utils.radio.lastfm_feed import LastFmBusy, LastFmFeed, LastFmMissing, LastFmUnavailable
from empiremuse.utils.turns import Turn

SONGS_MAX = 2000
KNOWN_FOR_S = 24 * 3600
EMPTY_FOR_S = 6 * 3600
FAILED_FOR_S = 60


class _Kept(NamedTuple):
    songs: list[Similar] | None  # ``None``: a leitura falhou
    for_s: float


def _key(song: Track) -> tuple[str, str]:
    """A gravação conta: o Last.fm dá listas diferentes para a versão ao vivo e a de estúdio."""
    return artist_key(song.artist), fold(song.title) or song.title.casefold()


class SimilarSongs:
    def __init__(self, feed: LastFmFeed, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._feed = feed
        self._kept: TLRUCache = TLRUCache(SONGS_MAX, ttu=lambda _key, kept, now: now + kept.for_s, timer=clock)
        self._reading: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

    @property
    def configured(self) -> bool:
        return self._feed.configured

    def forget_all(self) -> None:
        self._kept.clear()

    def known(self, song: Track) -> list[Similar]:
        """A lista que já está na memória, sem perguntar nada; vazia se não há."""
        kept = self._kept.get(_key(song))
        return (kept.songs or []) if kept else []

    async def read(self, song: Track, turn: Turn, wait_s: float) -> list[Similar]:
        """A lista de ``song``, vazia se o Last.fm não a conhece. ``LastFmUnavailable``: falhou, está sem chave ou a vez não chegou em ``wait_s``."""
        key = _key(song)
        async with self._reading.setdefault(key, asyncio.Lock()):
            kept = self._kept.get(key)
            if kept is None:
                kept = await self._ask(song, turn, wait_s)
                self._kept[key] = kept
        if kept.songs is None:
            raise LastFmUnavailable
        return kept.songs

    async def _ask(self, song: Track, turn: Turn, wait_s: float) -> _Kept:
        try:
            songs = await self._feed.similar_tracks(song, turn, wait_s)
        except LastFmBusy, LastFmMissing:
            raise  # nada foi perguntado: não é uma falha a lembrar
        except LastFmUnavailable:
            return _Kept(None, FAILED_FOR_S)
        return _Kept(songs, KNOWN_FOR_S if songs else EMPTY_FOR_S)
