"""A reserva do autoplay pelo Spotify: o ``limit`` chega à busca preso ao que a API aceita, e a resposta vira faixas sem quebrar com campos nulos.

Bug de produção (2.1.0): ``track_search`` não tinha ``limit`` (``TypeError``) e o laço lia ``result["tracks"]`` como lista, quando a busca devolve
``{"tracks": {"items": [...]}}``: o autoplay parava toda vez que a fila acabava.

Limite da API de busca do Spotify: documentação oficial (developer.spotify.com, "Search for Item"), ``limit`` de 0 a 10, padrão 5; o bot sempre
manda o valor, então o intervalo efetivo aqui é 1..10 (0 não busca nada).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from empiremuse.utils.music.audio_sources.spotify import SpotifyClient
from empiremuse.utils.music.models.next_song import spotify_tracks
from empiremuse.utils.music.models.tracks import PartialTrack

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]


def item(n: int) -> dict:
    return {
        "id": f"id{n}",
        "name": f"Faixa {n}",
        "duration_ms": 200_000 + n,
        "external_urls": {"spotify": f"https://open.spotify.com/track/id{n}"},
        "artists": [
            {"name": "Artista", "external_urls": {"spotify": "https://open.spotify.com/artist/a1"}},
            {"name": f"Convidado {n}", "external_urls": {"spotify": f"https://open.spotify.com/artist/c{n}"}},
        ],
        "album": {
            "name": f"Álbum {n}",
            "images": [{"url": f"https://i.scdn.co/image/{n}", "height": 640, "width": 640}],
            "external_urls": {"spotify": f"https://open.spotify.com/album/al{n}"},
        },
    }


def resposta_da_busca(quantos: int = 3) -> dict:
    """Formato real de ``GET /v1/search?type=track``: ``{"tracks": {"items": [...]}}``, não uma lista na raiz."""
    return {
        "tracks": {
            "href": "https://api.spotify.com/v1/search",
            "limit": 10,
            "offset": 0,
            "total": 500,
            "items": [item(n) for n in range(quantos)],
        }
    }


def cliente_spotify(resposta=None, erro=None):
    cliente = SpotifyClient.__new__(SpotifyClient)
    cliente.request = AsyncMock(return_value=resposta, side_effect=erro)
    return cliente


# ============================================================================ (a) track_search encaminha o limit


class TestTrackSearchLimit:
    @pytest.mark.parametrize(
        ("pedido", "enviado"), [(1, 1), (3, 3), (10, 10), (11, 10), (50, 10), (100, 10), (0, 1), (-5, 1)]
    )
    async def test_the_limit_is_forwarded_clamped_to_the_range_the_api_accepts(self, pedido, enviado):
        cliente = cliente_spotify(resposta_da_busca())

        await cliente.track_search("Artista", limit=pedido)

        assert cliente.request.await_args.kwargs["params"]["limit"] == enviado


# ============================================================================ a resposta da busca vira faixas do autoplay

PLAYER = SimpleNamespace(bot=SimpleNamespace(user=SimpleNamespace(id=999)))


async def test_the_search_result_becomes_autoplay_tracks_of_the_bot():
    primeira, *resto = spotify_tracks(PLAYER, resposta_da_busca(3))

    assert len(resto) == 2 and isinstance(primeira, PartialTrack)
    assert primeira.info["uri"] == "https://open.spotify.com/track/id0"
    assert (primeira.info["author"], primeira.info["title"], primeira.info["length"]) == ("Artista", "Faixa 0", 200_000)
    assert primeira.info["sourceName"] == "spotify" and primeira.info["extra"]["autoplay"] is True
    assert primeira.info["extra"]["requester"] == 999


@pytest.mark.parametrize("campo", ["id", "external_urls"])
async def test_an_item_without_id_or_uri_is_skipped_and_the_others_are_kept(campo):
    itens = [item(0), item(1), item(2)]
    del itens[1][campo]

    assert [t.info["identifier"] for t in spotify_tracks(PLAYER, {"tracks": {"items": itens}})] == ["id0", "id2"]


@pytest.mark.parametrize("resposta", [None, {}, {"tracks": None}, {"tracks": {"items": None}}])
async def test_an_answer_without_the_list_is_no_tracks(resposta):
    assert spotify_tracks(PLAYER, resposta) == []
