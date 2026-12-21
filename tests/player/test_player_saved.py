"""A música guardada numa playlist: a ficha tirada da faixa e a faixa refeita na hora de tocar (PT-29)."""

import pytest

from empiremuse.player.saved import item_fields, item_of, track_of
from tests.support.player_world import song

pytestmark = pytest.mark.critical

LINKS = {
    "youtube": "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
    "spotify": "https://open.spotify.com/track/abc123",
    "bandcamp": "https://banda.bandcamp.com/track/faixa-1",
}


def found(url, **kw):
    track = song("a", 1, **kw)
    track.uri, track.thumb = url, "https://i.ytimg.com/a.jpg"
    return track


@pytest.mark.parametrize("source", LINKS)
def test_the_song_comes_back_from_the_link_alone(source):
    track = track_of(item_of(found(LINKS[source])), 1001)

    assert (track.uri, track.info["sourceName"], track.requester) == (LINKS[source], source, 1001)
    assert (track.duration, track.is_stream, track.thumb) == (200_000, False, "https://i.ytimg.com/a.jpg")
    assert track.identifier == ("dQw4w9WgXcQ" if source == "youtube" else "")
    assert track.id is None and track.playlist is None  # nada do Lavalink, e o nome da playlist é particular


def test_a_stream_has_no_length_and_stays_a_stream():
    item = item_of(found(LINKS["youtube"], stream=True))

    assert item_fields(item)["duration_ms"] is None
    assert track_of(item, 1).is_stream is True


def test_the_title_loses_what_cannot_be_seen_and_a_long_one_is_cut():
    track = found(LINKS["spotify"])
    track.single_title, track.author = "Mú\u202esica\n" + "x" * 300, "\u200b"

    item = item_of(track)

    assert item.title.startswith("Música x") and len(item.title) <= 100 and item.author == ""
