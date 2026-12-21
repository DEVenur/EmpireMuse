"""Que link pode ser contado ou dito a um serviço de fora: o de um site conhecido, nunca o secreto (regra pura)."""

import pytest

from empiremuse.rules.public_link import public_link

pytestmark = pytest.mark.critical


@pytest.mark.parametrize(
    ("link", "public"),
    [
        ("https://www.youtube.com/watch?v=abcdefghijk", True),
        ("https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC", True),
        ("https://www.deezer.com/track/3135556", True),
        ("https://soundcloud.com/pessoa/musica", True),
        ("https://artista.bandcamp.com/track/musica", True),
        ("https://soundcloud.com/pessoa/musica/s-AbC123", False),
        ("https://soundcloud.com/pessoa/musica?secret_token=s-AbC123", False),
        ("https://soundcloud.com/pessoa/musica?secret%5Ftoken=s-AbC123", False),
        ("https://soundcloud.com/pessoa/musica?in=pessoa/sets/lista/s-AbC123", False),
        ("https://files.example.com/musica.mp3", False),
        ("http://127.0.0.1:8080/radio", False),
        ("https://youtube.com.example.com/watch?v=abcdefghijk", False),
        ("https://xbandcamp.com/track/musica", False),
        ("", False),
        (None, False),
    ],
)
def test_only_the_link_of_a_known_site_and_never_a_secret_one(link, public):
    assert (public_link(link) is not None) is public
