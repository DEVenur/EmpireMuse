"""Uma call com o gosto dela: o Last.fm e o Deezer são dublês, e o resto (memória, regra, motor, player) é o de verdade.

``similar`` = ``{título: [títulos parecidos]}``; cada título é de um artista próprio ("Artista de <título>")."""

from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace as NS
from zlib import crc32

from empiremuse.rules.group_taste import Similar
from empiremuse.rules.radio_shuffle import Track
from empiremuse.utils.music.deezer_song import DeezerSong
from empiremuse.utils.music.similar_songs import SimilarSongs
from tests.support.player_world import BOT_ID, World, song


def artist_of(title: str) -> str:
    return f"Artista de {title}"


def link_of(title: str) -> str:
    return f"https://www.deezer.com/track/{crc32(title.encode())}"


def track(title: str, requester: int = 1, *, uri: str | None = None, source: str = "deezer", **more):
    """Uma faixa do player com nome: a do bot (``requester=BOT_ID``) é do autoplay."""
    found = song(title, requester, autoplay=requester == BOT_ID, **more)
    found.title, found.uri = title, uri or link_of(title)
    found.info.update(title=title, author=artist_of(title), uri=found.uri, sourceName=source)
    found.identifier, found.ytid, found.playlist = title, None, None
    return found


def deezer_song(title: str) -> DeezerSong:
    return DeezerSong(title, 9, artist_of(title), title, 200_000, link_of(title), "https://cover/x.jpg", None)


class TasteWorld(World):
    def __init__(self, current="Agora", requester=1, *, similar=None, missing=(), node=(), people=3, **state):
        super().__init__(people=people, current=None, **state)
        self.similar, self.missing, self.node = similar or {}, set(missing), list(node)
        self.asked, self.searched, self.lastfm, self.deezer = [], [], None, None  # um erro aqui = a fonte está fora
        feed = NS(configured=True, similar_tracks=self._similar_tracks)
        self.pool.similar_songs = SimilarSongs(feed, clock=lambda: self.now)
        self.pool.deezer_songs = NS(find=self._find)
        self.pool.config = {"FORCE_USE_DEEZER_CLIENT": False}
        self.gate = asyncio.Event()  # fechado, segura a escolha no meio
        self.gate.set()
        self.feed = feed
        player = self.player
        player.autoplay, player.taste_rng, player.native_yt = True, random.Random(1104), False
        player.node = NS(info={"sourceManagers": ["deezer"]}, search_providers=[], get_tracks=self._node_tracks)
        if current:
            player.current = player.last_track = track(current, requester)

    async def _similar_tracks(self, asked, turn, wait_s):
        self.asked.append(asked.title)
        await self.gate.wait()
        if self.lastfm:
            raise self.lastfm
        titles = self.similar.get(asked.title, ())
        return [Similar(Track(artist_of(t), t), 1 - n / 100, 1000 - n) for n, t in enumerate(titles)]

    async def _find(self, wanted, turn, wait_s):
        self.searched.append(wanted.title)
        if self.deezer:
            raise self.deezer
        return None if wanted.title in self.missing else deezer_song(wanted.title)

    async def _node_tracks(self, query, **_):
        self.searched.append(query)
        return [track(title, BOT_ID) for title in self.node]

    def ready(self) -> list[str]:
        """As músicas prontas para tocar pelo autoplay (uma, no máximo)."""
        return [found.info["title"] for found in self.player.queue_autoplay]

    async def settle(self) -> None:
        """Deixa a escolha em segundo plano terminar."""
        while (task := self.player._suggestion_task) is not None:
            await asyncio.wait({task})
