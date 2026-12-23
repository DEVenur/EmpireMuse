"""A capa da faixa tem prioridade sobre a da coleção."""

import pytest

from empiremuse.utils.music.models import LavalinkPlaylist
from empiremuse.wavelink import Track
from tests.audio.test_md_link_fontes import info_lavalink

pytestmark = pytest.mark.regression

COVERS = ["https://example.org/a.jpg", "https://example.org/b.jpg"]
COLLECTION = "https://example.org/list.jpg"


def collection(kind, covers):
    tracks = [
        {"track": str(i), "info": info_lavalink(sourceName="spotify", artworkUrl=url), "pluginInfo": {}}
        for i, url in enumerate(covers)
    ]
    return LavalinkPlaylist(
        {"playlistInfo": {"name": "Lista"}, "tracks": tracks},
        url="https://example.org/list",
        pluginInfo={"type": kind, "artworkUrl": COLLECTION},
    )


def test_playlist_tracks_do_not_inherit_list_artwork():
    playlist = collection("playlist", COVERS)
    assert playlist.thumb == COLLECTION
    assert [track.thumb for track in playlist.tracks] == COVERS
    assert all(track.info["pluginInfo"] == {} for track in playlist.tracks)


@pytest.mark.parametrize("artwork", [COVERS[0], None, ""])
def test_plugin_artwork_is_only_a_fallback(artwork):
    track = Track("id", info_lavalink(artworkUrl=artwork), pluginInfo={"artworkUrl": COVERS[1]})
    assert track.thumb == (artwork or COVERS[1])


def test_album_artwork_only_fills_missing_covers():
    album = collection("album", [*COVERS, None])
    assert [track.thumb for track in album.tracks] == [*COVERS, COLLECTION]
