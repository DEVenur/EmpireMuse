"""Os links que o player aceita por "adicionar por URL": site por igualdade, só faixa, álbum e playlist, e o link que segue é montado aqui."""

import pytest

from empiremuse.rules.player_links import PlayerLink, read_player_link, read_track_link, short_player_link

pytestmark = pytest.mark.critical

VIDEO, LIST = "dQw4w9WgXcQ", "PLabc_123"
WATCH = f"https://www.youtube.com/watch?v={VIDEO}"
PLAYLIST = f"https://www.youtube.com/playlist?list={LIST}"
UUID = "0ab1c2d3-1111-2222-3333-444455556666"


@pytest.mark.parametrize(
    ("raw", "source", "url"),
    [
        (WATCH, "youtube", WATCH),
        (f"HTTPS://WWW.YouTube.COM/watch?v={VIDEO}&t=10", "youtube", WATCH),
        (f"https://youtu.be/{VIDEO}?si=x", "youtube", WATCH),
        (f"https://www.youtube.com/shorts/{VIDEO}", "youtube", WATCH),
        (f"https://music.youtube.com/watch?v={VIDEO}", "youtube", f"https://music.youtube.com/watch?v={VIDEO}"),
        (f"  {PLAYLIST}&si=x ", "youtube", PLAYLIST),
        (f"{WATCH}&list=RD{VIDEO}", "youtube", WATCH),
        ("https://soundcloud.com/artista/faixa?in=x/sets/y", "soundcloud", "https://soundcloud.com/artista/faixa"),
        ("https://soundcloud.com/artista/sets/disco", "soundcloud", "https://soundcloud.com/artista/sets/disco"),
        ("https://open.spotify.com/intl-pt/track/abc123?si=x", "spotify", "https://open.spotify.com/track/abc123"),
        ("https://open.spotify.com/album/abc123", "spotify", "https://open.spotify.com/album/abc123"),
        ("https://www.deezer.com/br/track/123", "deezer", "https://www.deezer.com/track/123"),
        ("https://deezer.com/playlist/123", "deezer", "https://www.deezer.com/playlist/123"),
        ("https://listen.tidal.com/album/1/track/2", "tidal", "https://tidal.com/track/2"),
        ("https://tidal.com/browse/album/1", "tidal", "https://tidal.com/album/1"),
        (f"https://tidal.com/playlist/{UUID}", "tidal", f"https://tidal.com/playlist/{UUID}"),
        ("https://music.apple.com/br/album/nome/12?i=34", "applemusic", "https://music.apple.com/br/album/12?i=34"),
        ("https://music.apple.com/br/playlist/x/pl.ab-1", "applemusic", "https://music.apple.com/br/playlist/pl.ab-1"),
        ("https://banda.bandcamp.com/track/faixa-1", "bandcamp", "https://banda.bandcamp.com/track/faixa-1"),
        ("https://BANDA.Bandcamp.com/album/disco/", "bandcamp", "https://banda.bandcamp.com/album/disco"),
    ],
)
def test_a_link_of_a_known_site_is_rebuilt_from_its_ids(raw, source, url):
    assert read_player_link(raw) == PlayerLink(source, url)


def test_a_video_inside_a_playlist_gives_both_links():
    for raw in (f"{WATCH}&list={LIST}", f"https://youtu.be/{VIDEO}?list={LIST}"):
        assert read_player_link(raw) == PlayerLink("youtube", WATCH, PLAYLIST)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "só texto",
        f"http://www.youtube.com/watch?v={VIDEO}",
        f"ytsearch:https://www.youtube.com/watch?v={VIDEO}",
        # sites parecidos
        f"https://www.youtube.com.example.com/watch?v={VIDEO}",
        f"https://notyoutube.com/watch?v={VIDEO}",
        f"https://www.youtube.com./watch?v={VIDEO}",
        f"https://www.youtube.com:443/watch?v={VIDEO}",
        f"https://pessoa@www.youtube.com/watch?v={VIDEO}",
        f"https://example.com\\@www.youtube.com/watch?v={VIDEO}",
        f"https://www.yоutube.com/watch?v={VIDEO}",
        "https://open.spotify.com./track/abc123",
        "https://xopen.spotify.com/track/abc123",
        "https://bandcamp.com/track/faixa",
        "https://xbandcamp.com/track/faixa",
        "https://.bandcamp.com/track/faixa",
        "https://a.b.bandcamp.com/track/faixa",
        "https://banda.bandcamp.com./track/faixa",
        "https://banda.bandcamp.com.example.com/track/faixa",
        # endereços e arquivos soltos
        "https://127.0.0.1/track/1",
        "https://[::1]/track/1",
        "https://example.com/faixa.mp3",
        "https://cdn.discordapp.com/attachments/1/2/faixa.mp3",
        # perfis, canais e buscas
        "https://www.youtube.com/@canal",
        "https://www.youtube.com/channel/UCabc",
        "https://www.youtube.com/results?search_query=x",
        f"https://www.youtube.com/playlist?list=RD{VIDEO}",
        "https://soundcloud.com/artista",
        "https://soundcloud.com/artista/likes",
        "https://soundcloud.com/search/sounds?q=x",
        "https://soundcloud.com/artista/faixa/s-segredo",
        "https://open.spotify.com/artist/abc123",
        "https://open.spotify.com/user/abc123",
        "https://open.spotify.com/search/x",
        "https://www.deezer.com/br/artist/123",
        "https://www.deezer.com/search/x",
        "https://tidal.com/artist/1",
        "https://music.apple.com/br/artist/x/1",
        "https://banda.bandcamp.com/music",
        # atalhos: só pelo leitor deles
        "https://spotify.link/abc",
        "https://on.soundcloud.com/abc",
        # texto junto e link comprido
        f"{WATCH} outra coisa",
        f"{WATCH}&x={'a' * 250}",
    ],
)
def test_everything_else_is_refused(raw):
    assert read_player_link(raw) is None


@pytest.mark.parametrize(
    ("raw", "url"),
    [
        ("https://spotify.link/abc", "https://spotify.link/abc"),
        ("https://ON.soundcloud.com/abc?x=1", "https://on.soundcloud.com/abc?x=1"),
        ("https://deezer.page.link/abc", "https://deezer.page.link/abc"),
        ("https://deezer.page.link/", None),
        ("http://on.soundcloud.com/abc", None),
        ("https://on.soundcloud.com.example.com/abc", None),
        ("https://on.soundcloud.com./abc", None),
        (f"https://on.soundcloud.com/{'a' * 250}", None),
        (WATCH, None),
    ],
)
def test_the_short_links_that_may_be_opened(raw, url):
    assert short_player_link(raw) == url


@pytest.mark.parametrize(
    ("raw", "url"),
    [
        (f"{WATCH}&list={LIST}", WATCH),
        (PLAYLIST, None),
        ("https://soundcloud.com/playlist/album?in=x/sets/y", "https://soundcloud.com/playlist/album"),
        ("https://soundcloud.com/artista/sets/disco", None),
        ("https://open.spotify.com/track/abc123", "https://open.spotify.com/track/abc123"),
        ("https://open.spotify.com/playlist/abc123", None),
        ("https://www.deezer.com/album/123", None),
        ("https://music.apple.com/br/album/nome/12?i=34", "https://music.apple.com/br/album/12?i=34"),
        ("https://music.apple.com/br/song/nome/12", "https://music.apple.com/br/song/12"),
        ("https://music.apple.com/br/album/nome/12", None),
        ("https://banda.bandcamp.com/track/playlist-1", "https://banda.bandcamp.com/track/playlist-1"),
        ("https://banda.bandcamp.com/album/disco", None),
        ("https://10.0.0.1/track/1", None),
        ("http://open.spotify.com/track/abc123", None),
    ],
)
def test_a_saved_song_is_the_link_of_one_track(raw, url):
    link = read_track_link(raw)

    assert (link.url if link else None) == url
    assert link is None or link.playlist_url == ""
