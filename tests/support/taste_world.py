"""Uma call com o gosto dela: o Last.fm e o Deezer são dublês, e o resto (memória, regra, motor, player) é o de verdade.

``similar`` = ``{título: [títulos parecidos]}``; cada título é de um artista próprio ("Artista de <título>"). Aqui o Deezer só acha músicas pelo
nome; com as listas dele, o mundo é ``DeezerWorld``."""

from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace as NS
from zlib import crc32

from empiremuse.rules.group_taste import Similar
from empiremuse.rules.radio_shuffle import Track
from empiremuse.utils.deezer_gate import DeezerGate
from empiremuse.utils.music.deezer_song import DeezerSong, DeezerSongs
from empiremuse.utils.music.similar_songs import SimilarSongs
from empiremuse.utils.radio.lastfm_feed import LastFmUnavailable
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
    def __init__(
        self, current="Agora", requester=1, *, similar=None, missing=(), node=(), people=3, group_taste=True, **state
    ):
        super().__init__(people=people, current=None, **state)
        self.similar, self.missing, self.node = similar or {}, set(missing), list(node)
        self.asked, self.searched, self.lastfm, self.deezer = [], [], None, None  # um erro aqui = a fonte está fora
        self.feed = NS(similar_tracks=self._similar_tracks)
        self.pool.deezer_songs = self.deezer_songs()
        self.pool.similar_songs = SimilarSongs(self.feed, self.pool.deezer_songs, clock=lambda: self.now)
        self.pool.config = {"FORCE_USE_DEEZER_CLIENT": False, "GROUP_TASTE": group_taste}
        self.gate = asyncio.Event()  # fechado, segura a escolha no meio
        self.gate.set()
        player = self.player
        player.autoplay, player.taste_rng, player.native_yt = True, random.Random(1104), False
        player.node = NS(info={"sourceManagers": ["deezer"]}, search_providers=[], get_tracks=self._node_tracks)
        if current:
            player.current = player.last_track = track(current, requester)

    def deezer_songs(self):
        async def nobody(*_):
            return None

        nothing = {"known": lambda _: None, "known_artist": lambda _: None, "know_artist": lambda *_: None}
        return NS(find=self._find, artist_of=nobody, **nothing)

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


class DeezerWorld(TasteWorld):
    """A call sem o Last.fm, com as classes de verdade da porta às listas do Deezer. ``artists`` = ``{artista: [(artista, título, rank)]}``, a rádio de
    cada um. ``asked_paths``: o que foi perguntado ao Deezer."""

    def __init__(self, artists, **state):
        self.artists, self.asked_paths = artists, []
        self.ids = {name: number for number, name in enumerate(artists, 1)}
        super().__init__(current=None, **state)
        self.lastfm = LastFmUnavailable()

    def deezer_songs(self):
        async def sleep(seconds):
            self.now += seconds
            await asyncio.sleep(0)

        gate = DeezerGate(self._deezer_answer, clock=lambda: self.now, sleep=sleep)
        return DeezerSongs(gate, clock=lambda: self.now)

    def _row(self, artist, title, rank=0):
        number = self.ids.setdefault(artist, len(self.ids) + 1)
        song_id = abs(hash((artist, title))) % 10**9 + 1
        return {"id": song_id, "title": title, "duration": 200, "rank": rank, "artist": {"id": number, "name": artist}}

    async def _deezer_answer(self, path, params):
        self.asked_paths.append(path)
        if self.deezer:
            raise self.deezer
        if path == "search":
            return {"data": [self._row(a, "Outra") for a in self.artists if params["q"].startswith(a)]}
        names = {number: name for name, number in self.ids.items()}
        rows = self.artists.get(names[int(path.split("/")[1])], ())
        return {"data": [self._row(*row) for row in rows]}

    async def asks(self, person, artist, title, **more):
        """Alguém pede uma música e ela toca."""
        await self.plays(by(artist, title, person, **more))

    async def plays(self, song):
        self.now += 200
        player = self.player
        if player.current is not None:
            player.played.append(player.current)
        player.current = player.last_track = song
        player.song_started(song)
        await self.settle()

    async def next(self):
        """A próxima do autoplay, tocada: ``(artista, título)``."""
        found = (await self.player.next_suggestion()).track
        await self.plays(found)
        return found.info["author"], found.info["title"]


def by(artist, title, requester=BOT_ID, **more):
    found = track(title, requester, **more)
    found.author = found.info["author"] = artist
    return found
