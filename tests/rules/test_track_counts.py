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
    ranking,
    read_songs,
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


def key(n):
    return song(n).item_id


def order(*counts, today=TODAY, salt=b"sal"):
    """A ordem das músicas com ``counts[n]`` vezes, pelo número de cada uma."""
    numbers = {key(n): n for n in range(len(counts))}
    return [numbers[each] for each in ranking({key(n): count for n, count in enumerate(counts)}, today, salt)]


def doc(n, day="2026-12-20"):
    return {**to_doc(song(n), day), "_id": doc_id(day, key(n))}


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
    key_of = lambda link: song_key(public_link(link))  # noqa: E731

    assert (
        key_of("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        == key_of("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=PLabc")
        == key_of("https://youtu.be/dQw4w9WgXcQ")
    )
    assert key_of("https://www.youtube.com/watch?v=dQw4w9WgXcQ") != key_of(
        "https://www.youtube.com/watch?v=dqw4w9wgxcq"
    )
    assert key_of("https://soundcloud.com/Artista/Musica") == key_of("https://soundcloud.com/artista/musica")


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


def test_fourteen_plays_stay_hidden_and_fifteen_show_without_the_number():
    assert order(14, 15, 40) == [2, 1]
    [first] = read_songs([key(2)], [{**doc(2), "n": 40}])
    assert not {"n", "40"} & {*asdict(first), *map(str, asdict(first).values())}


def test_the_order_goes_by_steps_and_inside_one_it_does_not_follow_the_count():
    counts = [15 + n for n in range(15)]

    assert order(*counts) == order(*reversed(counts)) != sorted(range(15))
    assert order(*counts, today="2026-12-22") != order(*counts)
    assert order(*counts, salt=b"outro") != order(*counts)  # só com a chave e o dia ninguém refaz a ordem
    assert order(*counts, 30)[0] == 15


def test_the_list_needs_ten_songs_stops_at_fifty_and_drops_the_hidden():
    songs = tuple(song(n) for n in range(60))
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
        {"_id": "2026-12-20:x"},
        {"_id": None},
    ],
)
def test_a_document_that_was_tampered_with_never_shows(tampered):
    assert read_songs([key(0)], [doc(0)]) != ()
    assert read_songs([key(0)], [{**doc(0), **tampered}]) == ()
    assert ranking({"x": 99}, TODAY, b"") == []


def test_the_document_has_only_the_song_and_the_day():
    saved = to_doc(song(1), TODAY)

    assert set(saved) == {"day", "source", "title", "author", "duration_ms", "url"}
    assert json.loads(json.dumps(saved)) == saved
    assert expires_at(TODAY).isoformat() == "2027-01-25T00:00:00+00:00"
    assert next_day_in(86_400 * 3 - 5) == 5
