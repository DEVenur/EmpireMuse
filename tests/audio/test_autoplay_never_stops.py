"""O autoplay não para enquanto há o que escolher, mesmo com tudo o que tocou recusado (I8c). A música recusada nunca volta; o artista dela, só quando
não sobra mais nada.

A busca pelo nome do artista só devolve músicas dele, com a recusada na frente, como nos sites de verdade."""

import random
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from empiremuse.utils.music.models import next_song
from empiremuse.utils.radio.lastfm_feed import LastFmUnavailable
from empiremuse.wavelink import TrackNotFound
from empiremuse.utils.turns import Turn
from tests.support.player_world import BOT_ID
from tests.support.taste_world import TasteWorld, artist_of, by, track

pytestmark = [pytest.mark.asyncio, pytest.mark.critical, pytest.mark.regression]

OWN = "Recomendada pela fonte"
SIMILAR = "Parecida"
# fonte: (o link, com um id no formato do site; o Last.fm pode saber dela, ela tem recomendações próprias)
SOURCES = {
    "spotify": ("https://open.spotify.com/track/7ouMYWpwJ422jRcDASZ{}", True, False),
    "applemusic": ("https://music.apple.com/br/album/x/1440650711?i=1440651{}", True, False),
    "http": ("https://cdn.example.com/{}.mp3", False, False),
    "youtube": ("https://www.youtube.com/watch?v=dQw4w9Wg{}", True, False),
    "youtube_native": ("https://www.youtube.com/watch?v=dQw4w9Wg{}", True, True),
    "deezer": ("https://www.deezer.com/track/3135{}", True, True),
    "soundcloud": ("https://soundcloud.com/artista/{}", True, True),
}


class Sites(TasteWorld):
    """As buscas do nó e o SoundCloud como são: por artista, só músicas dele; as recomendações, as da própria fonte (``own``)."""

    def __init__(self, source, lastfm="up", *, own=(OWN,), **kw):
        super().__init__(current=None, **kw)
        self.source, self.own = source, own
        self.player.native_yt = source == "youtube_native"
        self.player.node.search_providers = ["ytsearch"]
        self.lastfm = LastFmUnavailable() if lastfm == "down" else None
        self.pool.ytdl = NS(extract_info=self._soundcloud)
        self.bot.spotify = None
        self.bot.loop = NS(run_in_executor=self._run)

    async def _run(self, _executor, call):
        return call()

    def _soundcloud(self, link, download):
        assert link.endswith("/recommended") and not download
        return {"entries": [{"url": f"https://soundcloud.com/x/{n}", "title": name} for n, name in enumerate(self.own)]}

    async def _node_tracks(self, query, **_):
        self.searched.append(query)
        if query.startswith(("dzrec:", "https://www.youtube.com/")):
            return [track(title, BOT_ID) for title in self.own]
        artist = query.partition(":")[2]
        refused = artist.removeprefix("Artista de ")
        return [by(artist, refused), by(artist, f"Outra de {refused}")]

    def plays_and_is_refused(self, title):
        link = SOURCES[self.source][0].format(100 + len(self.player.played))
        song = track(title, uri=link, source=self.source.removesuffix("_native"))
        song.ytid = title if self.source.startswith("youtube") else None
        self.player.current = self.player.last_track = song
        self.player.song_started(song)
        self.player.refuse_current()
        self.player.played.append(song)

    def plays(self, song):
        """Uma música toca até o fim."""
        self.player.current = self.player.last_track = song
        self.player.song_started(song)
        self.player.drop_suggestion()
        self.player.played.append(song)

    async def next(self):
        return (await self.player.next_suggestion()).track


@pytest.mark.parametrize("songs", [("Primeira",), ("Primeira", "Segunda", "Terceira")], ids=["only_song", "all_songs"])
@pytest.mark.parametrize("lastfm", ["up", "unknown", "down"])
@pytest.mark.parametrize("source", SOURCES)
async def test_the_autoplay_goes_on_when_everything_was_refused(source, lastfm, songs):
    _, told, recommends = SOURCES[source]
    world = Sites(source, lastfm, similar=dict.fromkeys(songs, [SIMILAR]) if lastfm == "up" else {})
    for title in songs:
        world.plays_and_is_refused(title)

    song = await world.next()
    found = song.info["title"]

    if lastfm == "up" and told:
        assert (found, song.info["sourceName"]) == (SIMILAR, "deezer")
    else:
        assert found == (OWN if recommends else f"Outra de {songs[0]}")  # o artista recusado há mais tempo


async def test_a_long_run_of_refusals_never_stops_nor_repeats_a_refused_song():
    world, heard = Sites("spotify", "down"), []
    world.node = ["x"]
    names = (f"Outra {n}" for n in range(100))

    async def one_artist(query, **_):
        return [by("Artista de Primeira", title) for title in ("Primeira", *heard, next(names))]

    world.player.node.get_tracks = one_artist
    world.plays_and_is_refused("Primeira")
    for _ in range(20):
        song = await world.next()
        assert song is not None and song.title not in heard
        heard.append(song.title)
        world.player.current = world.player.last_track = song
        world.player.song_started(song)
        world.player.refuse_current()


async def test_the_search_starts_from_a_song_that_was_not_refused_when_there_is_one():
    world = Sites("deezer", "down")
    world.player.played.append(track("Antiga"))
    world.plays_and_is_refused("Recusada")

    assert (await world.next()).title == OWN and world.searched == ["dzrec:Antiga"]


async def test_the_refused_artist_waits_for_every_other_start():
    """A última que tocou foi recusada e a de antes só leva ao mesmo artista: a busca segue para a de outro artista."""
    world = Sites("spotify", "down")
    liked, same_artist = track("Antiga", source="spotify"), track("Do mesmo", source="spotify")
    same_artist.author = same_artist.info["author"] = artist_of("Recusada")
    for song in (liked, same_artist):
        world.player._remember(song)
        world.player.played.append(song)
    world.plays_and_is_refused("Recusada")

    assert (await world.next()).title == "Outra de Antiga"


async def test_a_start_with_two_songs_does_not_turn_around_while_another_has_more():
    """T-1134, call 3: a partida da música do bot só dava duas, do mesmo artista, e elas se repetiam para sempre."""
    world, heard = Sites("deezer", "down"), []
    others = [f"Outra {n}" for n in range(10)]

    async def recommended(query, **_):
        if query == "dzrec:Pedido da Bia":
            return [track(title, BOT_ID) for title in others]
        return [by("Benito", "O Maior Não"), by("Benito", "Perdeu o Cara")] if query.startswith("dzrec:") else []

    world.player.node.get_tracks = recommended
    for title, person in (("Pedido da Bia", 2), ("Pedido da Ana", 1)):
        world.plays(track(title, person))
    for _ in range(12):
        heard.append((await world.next()).title)
        world.plays(by(artist_of(heard[-1]) if heard[-1] in others else "Benito", heard[-1]))

    assert len(set(heard)) == 12, heard


async def test_a_song_like_the_refused_one_comes_before_the_refused_artist():
    """Tudo o que o Last.fm traz é parecido com as recusas: isso pesa contra, mas não cala o autoplay."""
    world = Sites("spotify", similar={"Primeira": [SIMILAR], "Segunda": [SIMILAR]})
    world.plays_and_is_refused("Primeira")
    await world.pool.similar_songs.read(next_song.song_of(world.player.current), Turn.AUTOPLAY, 0)
    world.plays_and_is_refused("Segunda")

    assert (await world.next()).info["title"] == SIMILAR


async def test_a_name_deezer_does_not_have_comes_before_the_refused_artist():
    world = Sites("spotify", similar={"Primeira": [SIMILAR]}, missing=[SIMILAR])
    world.plays_and_is_refused("Primeira")

    found = await world.next()

    assert (found.info["title"], found.info["sourceName"]) == (SIMILAR, "last.fm")


@pytest.mark.parametrize("leave", ["refused", "taken_out", "did_not_play"])
async def test_a_recommendation_without_artist_does_not_return_either(leave):
    """O SoundCloud recomenda só com o título; a faixa que tocou já tem o artista."""
    world = Sites("soundcloud", "down", own=("Recusada", "Livre"))
    world.plays_and_is_refused("Primeira" if leave != "refused" else "Recusada")
    if leave != "refused":
        first = await world.next()
        assert first.info["title"] == "Recusada"
        if leave == "taken_out":
            world.player._handed_over = None
            world.player.refuse_suggestions([first])

    assert (await world.next()).info["title"] == "Livre"


async def test_nothing_anywhere_is_the_only_end():
    world = Sites("spotify", "down")
    world.player.node.get_tracks = AsyncMock(side_effect=TrackNotFound)
    world.plays_and_is_refused("Primeira")

    choice = await next_song.choose_song(world.player, world.player.current, random.Random(1))

    assert choice == (None, None)


async def test_each_distinct_artist_query_that_hangs_is_waited_for_once(monkeypatch):
    monkeypatch.setattr(next_song, "SOURCE_S", 0)
    world = Sites("spotify", "down")
    asked = []

    async def hangs(query, **_):
        asked.append(query)
        raise TimeoutError

    world.player.node.get_tracks = hangs
    for title in ("Primeira", "Segunda"):
        world.plays_and_is_refused(title)

    choice = await next_song.choose_song(world.player, world.player.current, random.Random(1))

    assert isinstance(choice.error, TimeoutError)
    assert asked == [
        f"{provider}:Artista de {artist}" for artist in ("Segunda", "Primeira") for provider in ("spsearch", "ytsearch")
    ]


async def test_a_timeout_on_the_newest_artist_still_tries_the_older_artist():
    world = Sites("spotify", "down")
    for title in ("Primeira", "Segunda"):
        world.plays_and_is_refused(title)

    async def search(query, **_):
        if query.endswith("Segunda"):
            raise TimeoutError
        return [track("Playable", BOT_ID)]

    world.player.node.get_tracks = search
    assert (await world.next()).title == "Playable"
