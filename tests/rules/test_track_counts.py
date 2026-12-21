"""Regra pura das mais tocadas: o que conta, a chave da música e o que aparece (PT-35, PT-36)."""

import json
from dataclasses import asdict

import pytest

from empiremuse.rules.track_counts import (
    doc_id,
    expires_at,
    heard_enough,
    next_day_in,
    public_link,
    ranked,
    shown,
    song_key,
    to_doc,
)
from empiremuse.rules.user_playlists import Item

pytestmark = pytest.mark.critical

TODAY = "2026-12-21"


def video(n):
    return f"https://www.youtube.com/watch?v=video{n:06d}"


def song(n, **fields):
    link = public_link(fields.pop("link", video(n)))
    return Item(song_key(link), link.source, f"Música {n}", "Artista", 200_000, link.url, None, **fields)


def docs(*counts, day=TODAY):
    """Um documento por música, com ``counts[n]`` vezes."""
    return [{**to_doc(song(n), day), "_id": doc_id(day, song(n).item_id), "n": count} for n, count in enumerate(counts)]


@pytest.mark.parametrize(
    "link",
    [
        "https://soundcloud.com/artista/musica/s-AbC123",
        "https://soundcloud.com/artista/musica?secret_token=s-AbC123",
        "https://soundcloud.com/artista/musica?secret%5Ftoken=s-AbC123",
        "https://soundcloud.com/artista/musica?in=artista/sets/lista/s-AbC123",
        "https://cdn.example.com/musica.mp3",
        "http://127.0.0.1:8080/radio",
        "https://discord.com/channels/1/2/3",
        "",
        None,
    ],
)
def test_secret_and_direct_links_never_count(link):
    assert public_link(link) is None


def test_the_same_song_has_one_key_by_any_address_and_the_case_of_the_video_matters():
    key = lambda link: song_key(public_link(link))  # noqa: E731

    assert (
        key("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        == key("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=PLabc")
        == key("https://youtu.be/dQw4w9WgXcQ")
    )
    assert key("https://www.youtube.com/watch?v=dQw4w9WgXcQ") != key("https://www.youtube.com/watch?v=dqw4w9wgxcq")
    assert key("https://soundcloud.com/Artista/Musica") == key("https://soundcloud.com/artista/musica")


@pytest.mark.parametrize(
    ("heard_s", "duration_ms", "enough"),
    [
        (99, 200_000, False),
        (100, 200_000, True),
        (29, 40_000, False),
        (30, 40_000, True),
        (239, 3_600_000, False),
        (240, 3_600_000, True),
        (239, 0, False),
        (240, 0, True),
    ],
)
def test_heard_enough_is_half_the_song_or_four_minutes_and_never_under_30_seconds(heard_s, duration_ms, enough):
    assert heard_enough(heard_s, duration_ms) is enough


def test_fourteen_plays_stay_hidden_and_fifteen_show_in_order_without_the_number():
    songs = ranked(docs(14, 15, 40), TODAY)

    assert [item.title for item in songs] == ["Música 2", "Música 1"]
    assert not {"n", "40", "15"} & {*asdict(songs[0]), *map(str, asdict(songs[0]).values())}


def test_the_window_is_seven_days_and_adds_them_up():
    inside = docs(8, day="2026-12-15") + docs(7)
    outside = docs(0, 14, day="2026-12-14") + docs(0, 14, day="2026-12-22") + docs(0, 14)

    assert [item.title for item in ranked(inside + outside, TODAY)] == ["Música 0"]


def test_the_list_needs_ten_songs_stops_at_fifty_and_drops_the_hidden():
    songs = ranked(docs(*[20] * 60), TODAY)
    hidden = songs[0].item_id

    assert shown(songs[:9], ()) == ()
    assert shown(songs[:10], ()) == songs[:10]
    assert shown(songs[:10], {hidden}) == ()
    assert shown(songs, {hidden}) == songs[1:51]


@pytest.mark.parametrize(
    "tampered",
    [
        {"url": video(7)},  # a música escondida com o link de outra chave
        {"url": "http://169.254.169.254/latest"},
        {"n": "99"},
        {"n": True},
        {"_id": f"{TODAY}:x"},
        {"_id": None},
    ],
)
def test_a_document_that_was_tampered_with_never_shows(tampered):
    assert ranked([{**docs(99)[0], **tampered}], TODAY) == ()


def test_the_document_has_only_the_song_and_the_day():
    doc = to_doc(song(1), TODAY)

    assert set(doc) == {"day", "source", "title", "author", "duration_ms", "url"}
    assert json.loads(json.dumps(doc)) == doc
    assert expires_at(TODAY).isoformat() == "2027-01-25T00:00:00+00:00"
    assert next_day_in(86_400 * 3 - 5) == 5
