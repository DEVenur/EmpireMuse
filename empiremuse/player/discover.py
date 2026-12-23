"""As listas de descobrir (contrato do player, I8): as mais tocadas no bot e a parada do Brasil, do Deezer.

Cada linha leva um ``ref`` de quem pediu, como a da busca: serve para a capa, para tocar e para guardar. O número de vezes nunca sai, e o log
leva só o tipo da falha. "Parecidas" e os mixes, da mesma home, estão em ``similar.py`` e ``mixes.py`` e saem por ``rows`` daqui.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any, Optional

from empiremuse.player.refs import RefStore
from empiremuse.player.results import Refused
from empiremuse.player.saved import track_of
from empiremuse.player.search import PublicDNS
from empiremuse.player.snapshot import found_item
from empiremuse.rules.node_links import DEEZER
from empiremuse.rules.user_playlists import Item
from empiremuse.utils.music.deezer_song import DeezerSong, read_song
from empiremuse.utils.track_counts import CountsUnavailable, TrackCounts
from empiremuse.utils.music.live_mark import is_live
from empiremuse.utils.turns import Turn

logger = logging.getLogger(__name__)

TOP_BRASIL = "playlist/1111141961/tracks"  # a lista oficial do Deezer: ``chart/0`` seria a do país do IP do host
CHART_MAX = 50
CHART_FOR_S = 6 * 3600.0
RETRY_AFTER_S = 60.0  # depois de uma falha o site só é chamado de novo passado isto
TURN_WAIT_S = 5.0  # a resposta tem mais 5 s: alguém espera na tela
RECENT_SHOWN = 10  # "Tocaram há pouco"

UnsafeLinks = Callable[[int, Iterable[str], PublicDNS], Awaitable[frozenset[str] | Refused]]
Rows = list[dict[str, Any]]


class DiscoverUnavailable(Exception):
    """O banco ou o site de fora falhou e não há lista guardada."""


def deezer_item(song: DeezerSong) -> Item:
    return Item("", DEEZER, song.title, song.artist, song.duration_ms, song.link, song.cover or None, song.isrc)


def chart_songs(data: Any) -> tuple[Item, ...]:
    """As faixas da resposta do Deezer, na ordem dele; a que veio sem a forma esperada sai."""
    found = map(read_song, data["data"][:CHART_MAX])
    return tuple(deezer_item(song) for song in found if song is not None)


def recent_songs(played: Sequence[Any]) -> list[Any]:
    """Do histórico do player, as que tocaram há pouco: a mais nova primeiro, cada música uma vez, sem rádio ao vivo."""
    songs: dict[str, Any] = {}
    for track in reversed(played):
        if not is_live(track):
            songs.setdefault(track.uri or track.unique_id, track)
    return list(songs.values())[:RECENT_SHOWN]


class Discover:
    def __init__(
        self,
        pool: Any,
        counts: TrackCounts,
        refs: RefStore,
        unsafe_links: UnsafeLinks,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._pool, self._counts, self._refs = pool, counts, refs
        self._unsafe_links, self._clock = unsafe_links, clock
        self._dns = PublicDNS(clock)
        self._charting = asyncio.Lock()
        self._chart: Optional[tuple[Item, ...]] = None
        self._chart_until = float("-inf")

    # ------------------------------------------------------------------ as listas, sem os ``refs``

    async def top(self, user_id: int) -> list[Any]:
        """As mais tocadas no bot; vazia enquanto não há músicas suficientes."""
        try:
            songs = await self._counts.top()
        except CountsUnavailable:
            raise DiscoverUnavailable from None
        tracks = [track for song in songs if (track := track_of(song, user_id)) is not None]
        unsafe = await self._unsafe_links(user_id, (track.uri for track in tracks), self._dns)  # o link veio do banco
        if isinstance(unsafe, Refused):  # a vez da pessoa não chegou: nenhum link foi conferido
            raise DiscoverUnavailable
        return [track for track in tracks if track.uri not in unsafe]

    async def chart(self) -> tuple[Item, ...]:
        """A parada do Brasil. Se o Deezer falha, a última que ele deu continua valendo."""
        async with self._charting:
            if self._clock() >= self._chart_until:
                await self._read_chart()
        if self._chart is None:
            raise DiscoverUnavailable
        return self._chart

    async def _read_chart(self) -> None:
        try:
            asked = self._pool.deezer_gate.ask(TOP_BRASIL, {"limit": CHART_MAX}, Turn.SIMILAR, TURN_WAIT_S)
            songs = chart_songs(await asked)
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Descobrir: a parada do Deezer não foi lida (%s)", type(error).__name__)
            songs = ()
        if songs:
            self._chart = songs
        self._chart_until = self._clock() + (CHART_FOR_S if songs else RETRY_AFTER_S)

    # ------------------------------------------------------------------ o que sai, e o que se esquece

    def rows(self, user_id: int, tracks: Sequence[Any]) -> Rows:
        refs = self._refs.keep_list(user_id, tracks)
        return [
            {**found_item(track, ref), "duration_ms": track.duration or None}  # nem sempre se sabe a duração
            for track, ref in zip(tracks, refs, strict=True)
        ]

    def song_rows(self, user_id: int, songs: Iterable[Item]) -> Rows:
        return self.rows(user_id, [track for song in songs if (track := track_of(song, user_id)) is not None])

    def forget_user(self, user_id: int) -> None:
        """O apagamento de dados: as listas são iguais para todos, só os ``refs`` são da pessoa."""
        self._refs.forget_lists(user_id)
