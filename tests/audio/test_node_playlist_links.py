"""Playlists pedidas por link: o que vai ao nó, o que fica no cache e o link que aparece. Nó de verdade com a sessão HTTP falsa."""

import contextlib
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from empiremuse.i18n.service import get_i18n
from empiremuse.music_cog.tracks import TracksMixin
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.music.models import LavalinkPlaylist
from empiremuse.wavelink.node import Node

pytestmark = pytest.mark.asyncio

SP = "37i9dQZF1DXcBWIGoYBM5M"
SPOTIFY = f"https://open.spotify.com/playlist/{SP}"
YT = "https://www.youtube.com"
FIRST, SECOND = "a" * 11, "b" * 11


class AudioNode:
    """Guarda o que foi pedido e devolve uma playlist de ``source`` com as faixas ``ids``."""

    def __init__(self, source="spotify", ids=(FIRST, SECOND), name="L", sources=()):
        self.asked, self.cache, self.source, self.ids, self.name = [], {}, source, ids, name
        self.node = node = Node.__new__(Node)
        node.version, node.identifier, node.password = 4, "no", "x"
        node.rest_uri, node.session = "http://127.0.0.1:1", self
        node._client = NS(bot=NS(pool=NS(playlist_cache=self.cache)))
        node.info, node.search_providers, node.players = {"sourceManagers": list(sources)}, ["ytsearch"], {}
        node.available, node.get_tracks = True, node._get_tracks

    def _track(self, ident):
        info = {"identifier": ident, "title": "M", "author": "B", "length": 1, "isStream": False}
        return {"encoded": "E", "info": info | {"sourceName": self.source, "uri": f"https://example.org/{ident}"}}

    @contextlib.asynccontextmanager
    async def get(self, url, **_):
        self.asked.append(parse_qs(urlsplit(url).query)["identifier"][0])
        data = {"info": {"name": self.name}, "pluginInfo": {}, "tracks": [self._track(i) for i in self.ids]}
        yield NS(status=200, json=AsyncMock(return_value={"loadType": "playlist", "data": data}))

    async def load(self, query):
        return await self.node._get_tracks(query, playlist_cls=LavalinkPlaylist, requester=1)


@pytest.mark.regression
@pytest.mark.parametrize(
    ("query", "source", "key", "url"),
    [
        (f"{SPOTIFY}?si=x", "spotify", f"spotify:playlist:{SP}", SPOTIFY),
        (f"{YT}/playlist?list=PL1&si=x", "youtube", "youtube:PL1", f"{YT}/playlist?list=PL1"),
        ("https://www.deezer.com/br/album/12?utm=x", "deezer", "deezer:album:12", "https://www.deezer.com/album/12"),
        (
            "https://soundcloud.com/ana/sets/uma?si=x",
            "soundcloud",
            "soundcloud:ana:uma",
            "https://soundcloud.com/ana/sets/uma",
        ),
    ],
    ids=["spotify", "youtube", "deezer", "soundcloud"],
)
async def test_the_cache_key_the_sent_link_and_the_shown_link_are_the_same(query, source, key, url):
    node = AudioNode(source)
    result = await node.load(query)
    assert node.asked == [url] and result.url == url and list(node.cache) == [key]
    await node.load(url)
    assert len(node.asked) == 1


@pytest.mark.regression
@pytest.mark.parametrize(
    ("query", "source", "url"),
    [
        (f"{YT}/outra?list=PL1", "youtube", f"{YT}/outra?list=PL1"),
        ("https://soundcloud.com/ana/sets/uma/s-AbC", "soundcloud", "https://soundcloud.com/ana/sets/uma/s-AbC"),
        ("https://music.apple.com/br/album/x/12", "applemusic", "https://music.apple.com/br/album/x/12"),
        ("https://example.org/a", "spotify", ""),
        ("https://example.org/a", "deezer", ""),
        ("https://example.org/a", "applemusic", ""),
    ],
)
async def test_a_link_not_read_whole_goes_as_it_came_and_is_not_stored(query, source, url):
    node = AudioNode(source)
    result = await node.load(query)
    assert node.asked == [query] and node.cache == {} and result.url == url
    assert not any("list=" in track.uri for track in result.tracks)


@pytest.mark.regression
async def test_tracks_of_another_source_are_not_stored():
    node = AudioNode("deezer")
    await node.load(f"{YT}/playlist?list=PL1")
    assert node.cache == {}


@pytest.mark.critical
async def test_a_video_of_a_playlist_starts_by_it():
    node = AudioNode("youtube")
    result = await node.load(f"https://youtu.be/{SECOND}?list=PL1")
    assert [track.ytid for track in result.tracks] == [SECOND, FIRST]
    assert node.asked == [f"{YT}/watch?v={SECOND}&list=PL1"] and list(node.cache) == ["youtube:PL1"]
    assert result.url == f"{YT}/playlist?list=PL1"


@pytest.mark.critical
async def test_a_youtube_music_album_keeps_its_name_and_link():
    node = AudioNode("youtube", name="Album - Uma")
    result = await node.load("https://music.youtube.com/playlist?list=OLAK5uy_1&si=x")
    album = result.tracks[0].info["pluginInfo"]
    assert result.name == "Uma" and album["albumName"] == "Uma"
    assert album["albumUrl"] == "https://music.youtube.com/playlist?list=OLAK5uy_1"


# ---------------------------------------------------------------------- a busca do cog


def cog_with(monkeypatch, audio, spotify):
    monkeypatch.setattr(Node, "is_available", True)
    monkeypatch.setattr("empiremuse.music_cog.tracks.ensure_link_is_public", AsyncMock())
    deezer = NS(get_tracks=AsyncMock(return_value=None))
    pool = NS(config={"FORCE_USE_DEEZER_CLIENT": False}, spotify=spotify, deezer=deezer, i18n=get_i18n())
    cog = TracksMixin()
    cog.bot = NS(music=NS(nodes={"no": audio.node}), pool=pool, spotify=spotify)
    return cog


@pytest.mark.critical
@pytest.mark.parametrize("sources", [["spotify"], []], ids=["nó com Spotify", "nó sem Spotify"])
async def test_a_pasted_link_loads_by_the_node_or_by_the_bot(monkeypatch, sources):
    audio, spotify = AudioNode(sources=sources), NS(get_tracks=AsyncMock(return_value=["faixa"]))
    cog = cog_with(monkeypatch, audio, spotify)
    tracks, _ = await cog.get_tracks(f"{SPOTIFY}?si=x>", NS(guild=None), NS(id=1), source=False)
    if sources:
        assert tracks.url == SPOTIFY and audio.asked == [SPOTIFY] and not spotify.get_tracks.await_count
    else:
        assert tracks == ["faixa"] and audio.asked == [] and spotify.get_tracks.await_count == 1


@pytest.mark.regression
@pytest.mark.parametrize("client", [True, False], ids=["com o cliente do Spotify", "sem credenciais"])
async def test_a_playlist_by_a_short_link_always_has_a_link(monkeypatch, client):
    short, audio = "https://spotify.link/abc", AudioNode(sources=["spotify"])
    spotify = NS(open_short_link=AsyncMock(return_value=NS(url=SPOTIFY))) if client else None
    cog = cog_with(monkeypatch, audio, spotify)
    tracks, _ = await cog.get_tracks(short, NS(guild=None), NS(id=1), source=False)
    assert audio.asked == [tracks.url] == [SPOTIFY if client else short]


@pytest.mark.critical
async def test_a_short_link_without_https_gets_an_explanation(monkeypatch):
    cog = cog_with(monkeypatch, AudioNode(), None)
    with pytest.raises(GenericError, match="precisa começar com"):
        await cog.get_tracks("http://spotify.link/abc", NS(guild=NS(id=1, preferred_locale=None)), NS(id=1))
