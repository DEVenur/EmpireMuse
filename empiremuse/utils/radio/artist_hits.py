"""As maiores músicas dos artistas de uma estação da rádio personalizada: de cada um, a lista do Last.fm se ela é de agora; senão, a do Deezer."""

from __future__ import annotations

from collections.abc import Sequence

from empiremuse.rules.radio_hits import Hit, artist_share, build_hits
from empiremuse.rules.radio_station import POOL_MAX
from empiremuse.utils.radio.deezer_feed import DeezerFeed, DeezerUnavailable
from empiremuse.utils.radio.lastfm_feed import LastFmFeed, LastFmUnavailable
from empiremuse.utils.radio.track_feed import FeedResult, Listed


class ArtistHits:
    def __init__(self, lastfm: LastFmFeed, deezer: DeezerFeed) -> None:
        self._lastfm, self._deezer = lastfm, deezer

    async def _of(self, artist: str) -> tuple[list[Hit], Listed]:
        """Uma lista do Deezer de agora vale mais que uma velha do Last.fm. Só o Deezer diz que ninguém conhece o artista (``unknown``)."""
        try:
            old, listed = await self._lastfm.artist_hits(artist)
        except LastFmUnavailable:
            old = []
        else:
            if old and not listed.stale:
                return old, listed
        try:
            hits, listed = await self._deezer.artist_hits(artist)
        except DeezerUnavailable:
            if not old:
                raise
            hits = []
        return (hits, listed) if hits or not old else (old, Listed([], stale=True))

    async def artists_tracks(self, artists: Sequence[str]) -> FeedResult:
        """As maiores músicas de cada artista, a primeira de cada um antes da segunda de qualquer um. Um artista que não veio agora não derruba a estação:
        vale o resto. Só se NADA veio é que ``DeezerUnavailable`` sobe."""
        share = artist_share(len(artists))
        hits: list[Hit] = []
        unknown: list[str] = []
        failed, complete = False, True
        for artist in artists:
            try:
                found, listed = await self._of(artist)
            except DeezerUnavailable:
                failed = True
                continue
            # o limite é por artista PEDIDO: no Deezer, a lista dele traz participações na música de outros
            songs = build_hits(found, share, share)
            hits.extend(Hit(0, song.artist, song.title, -place, song.duration_ms) for place, song in enumerate(songs))
            complete = complete and not listed.stale
            if listed.unknown:
                unknown.append(artist)
        if not hits and failed:
            raise DeezerUnavailable
        return FeedResult(build_hits(hits, POOL_MAX, POOL_MAX), tuple(unknown), complete=complete and not failed)
