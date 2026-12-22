"""As listas do cliente do Deezer do bot (usado quando nenhum nó tem o Deezer): cada faixa sai com os dados dela. Sem rede."""

import asyncio

import pytest
from cachetools import TTLCache

from empiremuse.utils.music.audio_sources.deezer import DeezerClient
from empiremuse.utils.music.errors import GenericError

pytestmark = pytest.mark.regression

ALBUM = {
    "title": "Disco",
    "cover_big": "https://cdn.example/disco.jpg",
    "tracklist": "https://api.deezer.com/album/9/tracks",
}


def track(n, **fields):
    return {
        "id": n,
        "title": f"Faixa {n}",
        "link": f"https://www.deezer.com/track/{n}",
        "duration": 60 * n,
        "artist": {"id": 100 + n, "name": f"Artista {n}"},
        **fields,
    }


def read(client, url):
    return asyncio.run(client.get_tracks(1, url, search=False))


def facts(found):
    return [(t.info["title"], t.info["author"], t.info["length"], t.info["identifier"], t.info["uri"]) for t in found]


def expected(*numbers):
    return [(f"Faixa {n}", f"Artista {n}", 60_000 * n, str(n), f"https://www.deezer.com/track/{n}") for n in numbers]


def test_cada_faixa_da_playlist_tem_os_proprios_dados():
    client = DeezerClient()

    async def playlist(_id):
        songs = [track(1, album=ALBUM), track(2, album=ALBUM | {"cover_big": "https://cdn.example/2.jpg"})]
        return {"title": "Festa", "picture_big": "https://cdn.example/festa.jpg", "tracks": {"data": songs}}

    client.get_playlist_info = playlist
    found = read(client, "https://www.deezer.com/playlist/77")

    assert facts(found.tracks) == expected(1, 2)
    assert [t.info["artworkUrl"] for t in found.tracks] == [ALBUM["cover_big"], "https://cdn.example/2.jpg"]


@pytest.mark.regression
def test_um_album_sem_musicas_diz_que_nao_ha_resultado():
    client = DeezerClient()

    async def album(_id):
        return {**ALBUM, "link": "https://www.deezer.com/album/9", "tracks": {"data": []}}

    client.get_album_info = album
    with pytest.raises(GenericError):
        read(client, "https://www.deezer.com/album/9")


@pytest.mark.parametrize("numbers", [(1,), (1, 2)], ids=["uma_faixa", "duas_faixas"])
def test_as_faixas_de_um_album_usam_os_dados_dele(numbers):
    client = DeezerClient()

    async def album(_id):
        songs = [track(n) for n in numbers]
        return {**ALBUM, "link": "https://www.deezer.com/album/9", "tracks": {"data": songs}}

    client.get_album_info = album
    found = read(client, "https://www.deezer.com/album/9")
    songs = found if isinstance(found, list) else found.tracks

    assert facts(songs) == expected(*numbers)
    assert songs[0].info["artworkUrl"] == ALBUM["cover_big"]
    assert songs[0].info["extra"]["album"] == {"name": "Disco", "url": "https://deezer.com/album/9/tracks"}


def test_o_cache_compartilhado_ainda_vazio_e_usado():
    shared = TTLCache(maxsize=10, ttl=60)
    assert DeezerClient(shared).cache is shared
