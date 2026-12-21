"""Os nomes de uma música: de quem ela é, qual gravação e se o link pode sair do bot (regras puras)."""

import pytest

from empiremuse.rules.public_link import public_link
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import other_recording, read_names, same_song, song_key

pytestmark = pytest.mark.critical


@pytest.mark.parametrize(
    ("asked", "found", "refused"),
    [
        (("Queen", "Bohemian Rhapsody"), "Queen - Bohemian Rhapsody (Official Video)", False),
        (("Queen", "Bohemian Rhapsody"), "Bohemian Rhapsody (Live at Wembley)", True),
        (("Queen", "Bohemian Rhapsody"), "Bohemian Rhapsody (Karaokê)", True),
        (("Queen", "Bohemian Rhapsody"), "Bohemian Rhapsody - Piano Cover", True),
        (("Dupla", "Evidências"), "Evidências (Ao Vivo)", True),
        (("Dupla", "Evidências (Ao Vivo)"), "Dupla - Evidências (Ao Vivo em Goiânia) DVD Ao Vivo", False),
        (("Oasis", "Live Forever"), "Oasis - Live Forever", False),
        (("Oasis", "Live Forever"), "Oasis - Live Forever (Live)", True),  # o "live" do nome não libera a gravação
        (("Live", "Lightning Crashes"), "Live - Lightning Crashes", False),
        (("Alguém", "Alive"), "Alive", False),
    ],
)
def test_a_recording_nobody_asked_for_is_refused(asked, found, refused):
    assert other_recording(Track(*asked), found) is refused


@pytest.mark.parametrize(
    ("found", "same"),
    [
        (("Beyoncé", "Halo"), True),
        (("BEYONCE", "HALO!"), True),
        (("Beyoncé", "Halo (feat. Alguém)"), True),
        (("Beyoncé", "Halo (Remastered 2015)"), True),
        (("Beyoncé", "Halo (Ao Vivo)"), False),
        (("Beyoncé", "Hello"), False),
        (("Outra", "Halo"), False),
    ],
)
def test_the_same_song_whatever_the_accents_and_the_guests(found, same):
    assert same_song(Track("Beyoncé", "Halo"), Track(*found)) is same


def test_the_recordings_of_a_song_share_one_key():
    keys = {song_key(Track("Queen", t)) for t in ("One Vision", "One Vision (Live)", "One Vision - Remastered 2011")}
    assert len(keys) == 1
    assert song_key(Track("Jorge e Mateus", "Propaganda")) == song_key(Track("Jorge & Mateus", "Propaganda"))


@pytest.mark.parametrize(
    ("source", "artist", "title", "names"),
    [
        ("youtube", "Queen - Topic", "One Vision", ("Queen", "One Vision")),
        ("youtube", "QueenVEVO", "Queen - One Vision (Official Video)", ("Queen", "One Vision")),
        ("youtube", "Canal", "Queen feat. Alguém - One Vision [Lyrics] | HD", ("Queen", "One Vision")),
        ("youtube", "Queen", "One Vision - Queen", ("Queen", "One Vision")),  # o canal diz qual lado é o artista
        ("youtube", "Canal", "Evidências - Ao Vivo", ("Canal", "Evidências - Ao Vivo")),
        ("youtube", "Canal", "Queen - One Vision (Official Live Video)", ("Queen", "One Vision (Official Live Video)")),
        ("soundcloud", "QueenVEVO", "One Vision", ("Queen", "One Vision")),
        ("deezer", "Tyler, The Creator", "EARFQUAKE", ("Tyler, The Creator", "EARFQUAKE")),
        ("spotify", "Queen, David Bowie", "Under Pressure - Remastered 2011", ("Queen", "Under Pressure")),
        ("youtube", "Release - Topic", "One Vision", None),
        ("youtube", "Canal", "a\u202eb", None),
        ("deezer", "", "One Vision", None),
    ],
)
def test_the_names_of_a_song_by_where_it_came_from(source, artist, title, names):
    assert read_names(source, artist, title) == (Track(*names) if names else None)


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
        ("https://files.example.com/musica.mp3", False),
        ("https://youtube.com.example.com/watch?v=abcdefghijk", False),
        ("https://xbandcamp.com/track/musica", False),
        ("", False),
        (None, False),
    ],
)
def test_only_the_link_of_a_known_site_and_never_a_secret_one(link, public):
    assert public_link(link) is public


@pytest.mark.regression
def test_a_huge_name_is_cut_before_it_is_read():
    """Sem o corte, os espaços fazem a leitura custar o quadrado do tamanho, com o laço do bot parado."""
    assert read_names("http", "Queen" + " " * 300_000 + "x", "One Vision" + " " * 300_000 + "x") == Track(
        "Queen", "One Vision"
    )
