"""Os mixes da home (contrato do player, I8b): 8 por dia UTC, 30 músicas populares de um gênero cada um, iguais para todo mundo.

São montados em segundo plano, um por vez, na subida e na virada do dia; um pedido só lê o que está pronto. Na virada os de ontem ficam até todos os
novos estarem prontos, e então trocam juntos. Só memória: um reinício monta de novo. O log leva só o tipo da falha.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, NamedTuple, Optional

from empiremuse.player.discover import deezer_item
from empiremuse.rules.mixes import LEAST_SONGS, PER_ARTIST, PER_GROUP, SONGS, TRIES, drawn, genres_from
from empiremuse.rules.radio_genres import Genre, find_genre, genre_groups, shipped_catalog
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import artist_key
from empiremuse.rules.track_counts import day_of, next_day_in
from empiremuse.rules.user_playlists import Item
from empiremuse.utils.deezer_gate import REFRESH_WAIT_S, DeezerDown
from empiremuse.utils.radio.track_feed import FeedUnavailable
from empiremuse.utils.turns import Turn

logger = logging.getLogger(__name__)

FAILURES_IN_A_ROW = 3  # buscas seguidas sem resposta que dizem que o Deezer está fora, e não que um nome deu erro
RETRY_AFTER_S = 30 * 60
MIDNIGHT_SLACK_S = 1.0
COVERS = 4


class Mix(NamedTuple):
    id: str  # o do gênero
    songs: tuple[Item, ...]

    @property
    def duration_ms(self) -> int:
        return sum(song.duration_ms or 0 for song in self.songs)

    @property
    def covers(self) -> tuple[Item, ...]:
        """As primeiras músicas de capas diferentes."""
        found: dict[str, Item] = {}
        for song in self.songs:
            if song.cover_url:
                found.setdefault(song.cover_url, song)
        return tuple(found.values())[:COVERS]


class Shelf(NamedTuple):
    """Os mixes de um dia, na ordem em que ficaram prontos."""

    day: str
    mixes: Mapping[str, Mix]


class SourceDown(Exception):
    """O Deezer não respondeu: o que falta fica para a próxima tentativa."""


class Mixes:
    def __init__(
        self,
        pool: Any,
        *,
        wall_clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._pool, self._wall_clock, self._sleep = pool, wall_clock, sleep
        self._shown: Optional[Shelf] = None
        self._next = Shelf("", {})  # os do dia que está sendo montado
        self._out: frozenset[str] = frozenset()  # os gêneros que ficaram de fora nesse dia
        # os de lista incompleta e curta: só nesta montagem, a próxima tenta de novo
        self._tried: frozenset[str] = frozenset()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task[None]] = None

    # ------------------------------------------------------------------ o que se lê

    def today(self) -> Shelf:
        """O que está pronto; nunca começa uma montagem."""
        return self._shown or Shelf(self._day(), {})

    def _day(self) -> str:
        return day_of(self._wall_clock())

    # ------------------------------------------------------------------ vida

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._task = loop.create_task(self._run())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        self._loop = self._task = None

    def forget_all(self) -> None:
        """``hardreset``: some tudo, e a montagem recomeça do zero."""
        loop = self._loop
        self.stop()
        self._shown, self._next, self._out = None, Shelf("", {}), frozenset()
        if loop is not None:
            self.start(loop)

    async def _run(self) -> None:
        while True:
            day = self._day()
            try:
                done = await self._build(day)
            except SourceDown:
                done = False
            except Exception as error:  # noqa: BLE001 - a próxima tentativa segue; só o tipo vai ao log
                logger.warning("Mixes: a montagem falhou (%s)", type(error).__name__)
                done = False
            if day != self._day():
                continue  # o dia virou no meio
            midnight = next_day_in(self._wall_clock()) + MIDNIGHT_SLACK_S
            await self._sleep(midnight if done else min(RETRY_AFTER_S, midnight))

    # ------------------------------------------------------------------ montagem

    async def _build(self, day: str) -> bool:
        """Monta o que falta de ``day``. Falso = o dia virou no meio, ou nada ficou pronto."""
        if self._next.day != day:
            self._next, self._out = Shelf(day, {}), frozenset()
        self._tried = frozenset()
        groups = [genres_from(day, genres) for _, genres in genre_groups(shipped_catalog())]
        for place in range(PER_GROUP):
            for genres in groups:
                await self._fill(day, genres, place + 1)
                if day != self._day():
                    return False
        if not self._next.mixes:
            return False
        self._shown = self._next
        return True

    async def _fill(self, day: str, genres: list[str], wanted: int) -> None:
        """Deixa ``wanted`` mixes prontos deste grupo; o gênero com poucas músicas dá a vez ao próximo."""
        for genre_id in genres:
            if sum(ready in genres for ready in self._next.mixes) >= wanted or day != self._day():
                return
            genre = find_genre(shipped_catalog(), genre_id)
            if genre is None or genre_id in self._next.mixes or genre_id in self._out or genre_id in self._tried:
                continue
            songs, complete = await self._songs(day, genre)
            if len(songs) < LEAST_SONGS:
                if complete:
                    self._out |= {genre_id}
                else:  # parte da lista não veio: poucas músicas agora não querem dizer poucas no dia
                    self._tried |= {genre_id}
                continue
            self._next = Shelf(day, {**self._next.mixes, genre_id: Mix(genre_id, songs)})
            if self._shown is None or self._shown.day == day:
                self._shown = self._next  # sem os de ontem, cada um aparece quando fica pronto

    async def _songs(self, day: str, genre: Genre) -> tuple[tuple[Item, ...], bool]:
        """As músicas do mix e se a lista do gênero veio inteira."""
        try:
            feed = await self._pool.radio.deezer.genre_tracks(genre)
        except FeedUnavailable as error:
            logger.warning("Mixes: a lista de um gênero não veio (%s)", type(error).__name__)
            raise SourceDown from None
        found: dict[str, Item] = {}  # pelo id no Deezer: dois nomes podem ser a mesma música
        artists: Counter[str] = Counter()
        tries = failures = 0
        for name in drawn(day, genre.id, feed.tracks):
            if len(found) == SONGS or tries == TRIES:
                break
            if artists[artist_key(name.artist)] >= PER_ARTIST:
                continue
            tries += 1
            try:
                song = await self._pool.deezer_songs.find(name, Turn.REFRESH, REFRESH_WAIT_S)
            except DeezerDown:
                failures += 1
                if failures == FAILURES_IN_A_ROW:
                    raise SourceDown from None
                if left := self._pool.deezer_gate.rest_left():  # cada falha com o seu descanso, e só o que falta dele
                    await self._sleep(left + 1)
                continue
            failures = 0
            if song is not None and song.id not in found:
                found[song.id] = deezer_item(song)
                artists[artist_key(name.artist)] += 1
        return tuple(found.values()), feed.complete
