"""Cada faixa de um álbum tem o próprio ``pluginInfo``."""

import pytest

from empiremuse.utils.music.models import LavalinkPlaylist, LavalinkTrack
from tests.audio.test_md_link_fontes import info_lavalink

pytestmark = pytest.mark.regression


def test_a_faixa_com_o_nome_do_album_nao_tira_o_album_das_outras():
    album = {"type": "album", "albumName": "Disco", "albumUrl": "https://example.com/disco"}
    tracks = [{"track": str(n), "info": info_lavalink(title=title)} for n, title in enumerate(("Disco", "Outra"))]
    playlist = LavalinkPlaylist(
        {"playlistInfo": {"name": "Disco"}, "tracks": tracks},
        url="https://example.com/disco",
        pluginInfo=album,
        track_cls=LavalinkTrack,
    )
    assert [track.album_name for track in playlist.tracks] == ["", "Disco"]
    assert playlist.tracks[1].album_url == "https://example.com/disco"
