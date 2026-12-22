"""Regras puras das playlists de cada pessoa: nome, documento lido como texto de fora, limites e as mudanças de um pedido."""

from dataclasses import asdict, replace

import pytest

from empiremuse.rules.isrc import valid_isrc
from empiremuse.rules.user_playlists import (
    NO_FAVORITES,
    Add,
    Item,
    ItemMissing,
    Limits,
    Move,
    Playlist,
    PlaylistFull,
    Remove,
    Rename,
    apply_ops,
    clean_description,
    clean_name,
    copy_name,
    favorites_from_doc,
    favorites_key,
    fit_name,
    from_doc,
    is_rev,
    limits_of,
    star_ops,
    to_doc,
)

pytestmark = pytest.mark.critical

IDS = {name: name * 16 for name in "abcdef"}


def item(name, **kw):
    return Item(IDS[name], "youtube", f"Música {name}", "Artista", 1000, f"https://example.com/{name}", **kw)


def playlist(names="abc"):
    return Playlist("0" * 16, "Festa", tuple(map(item, names)), 1, 10, 20)


def video(name, n):
    """Uma música com um link que os sites aceitos têm."""
    return replace(item(name), url=f"https://www.youtube.com/watch?v=video{n:06d}")


def order(playlist):
    return "".join(entry.item_id[0] for entry in playlist.items)


@pytest.mark.parametrize(
    ("ops", "expected"),
    [
        ([Move(IDS["c"], IDS["a"])], "cab"),
        ([Move(IDS["a"], None)], "bca"),
        ([Move(IDS["b"], IDS["b"])], "abc"),
        ([Remove(IDS["b"]), Add(item("d")), Move(IDS["d"], IDS["a"])], "dac"),
        ([Add(item("d"), IDS["b"])], "adbc"),
    ],
)
def test_the_changes_apply_in_order(ops, expected):
    before = playlist()

    assert order(apply_ops(before, ops, 10).playlist) == expected
    assert order(before) == "abc"


def test_one_change_that_does_not_fit_or_does_not_exist_undoes_the_request():
    with pytest.raises(ItemMissing):
        apply_ops(playlist(), [Rename("Outra"), Remove(IDS["f"])], 10)
    with pytest.raises(ItemMissing):
        apply_ops(playlist(), [Move(IDS["a"], IDS["f"])], 10)
    with pytest.raises(PlaylistFull):
        apply_ops(playlist(), [Add(item("d"))], 3)
    # acima do limite (a configuração baixou): tirar e renomear continuam valendo
    assert order(apply_ops(playlist(), [Remove(IDS["a"]), Rename("Outra")], 1).playlist) == "bc"


def test_an_add_before_a_song_that_is_not_there_says_which_field():
    with pytest.raises(ItemMissing) as missing:
        apply_ops(playlist(), [Add(item("d"), IDS["f"])], 10)
    assert missing.value.field == "before_id"


def test_a_move_before_a_song_that_is_not_there_says_which_field():
    with pytest.raises(ItemMissing) as missing:
        apply_ops(playlist(), [Move(IDS["a"], IDS["f"])], 10)
    assert missing.value.field == "before_id"


def test_what_left_goes_back_to_its_place_from_the_last_to_the_first():
    before = playlist("abcd")
    changed = apply_ops(before, [Remove(IDS[name]) for name in "bcd"], 10)

    assert [(gone.item.item_id[0], gone.before_id) for gone in changed.removed] == [
        ("b", IDS["c"]),
        ("c", IDS["d"]),
        ("d", None),
    ]
    back = [Add(gone.item, gone.before_id) for gone in reversed(changed.removed)]
    assert apply_ops(changed.playlist, back, 10).playlist == before


def test_a_song_added_twice_gets_an_id_of_its_own():
    twice = apply_ops(playlist("a"), [Add(item("a"))], 10).playlist.items

    assert [entry.url for entry in twice] == [item("a").url] * 2
    assert len({entry.item_id for entry in twice}) == 2


def favorites(*songs):
    return replace(NO_FAVORITES, items=songs, rev=1)


def test_the_favourites_keep_each_song_once_even_when_full():
    mine = favorites(video("a", 1), video("b", 2))
    again = replace(video("c", 1), url="https://youtu.be/video000001")

    assert apply_ops(mine, [Add(again), Add(video("d", 2))], 2).playlist == mine
    with pytest.raises(PlaylistFull):
        apply_ops(mine, [Add(video("c", 3))], 2)
    left = apply_ops(mine, [Remove(IDS["a"]), Add(again)], 2).playlist
    assert order(left) == "bc"


def test_the_star_goes_on_once_and_off_with_every_song_of_that_link():
    mine = favorites(video("a", 1), video("b", 2), video("c", 1))  # duas iguais: só um documento mexido por fora
    song = video("d", 1)

    assert apply_ops(mine, star_ops(mine, song, True), 9).playlist == mine
    off = apply_ops(mine, star_ops(mine, song, False), 9)
    assert (order(off.playlist), len(off.removed)) == ("b", 2)
    assert star_ops(off.playlist, song, False) == []


@pytest.mark.parametrize(
    "broken",
    [
        {"rev": {"$gt": 0}},
        {"items": None},
        {"items": ["lixo"]},
        {"items": [{"item_id": "a" * 16}, {"item_id": "a" * 16}]},
        {"items": [{**asdict(video("a", 1)), "url": [video("a", 1).url]}]},
        {"items": [{**asdict(video("a", 1)), "title": 5}]},
        {"items": [{**asdict(video("a", 1)), "author": None}]},
        {"items": [{**asdict(video("a", 1)), "cover_url": {"$ne": 1}}]},
    ],
)
def test_favourites_that_a_rewrite_would_shrink_are_not_read(broken):
    doc = to_doc(favorites(video("a", 1)), "1001")

    assert (doc["_id"], favorites_from_doc(doc)) == (favorites_key("1001"), favorites(video("a", 1)))
    assert favorites_from_doc({**doc, **broken}) is None


BAD_ISRC = [
    'BRABC26"0001',
    "BRABC26000012",
    "BRABC2600001\n",
    "BRABC260000\u0661",
    "\u0131RABC2600001",
    {"$ne": 1},
    5,
    None,
]


@pytest.mark.parametrize("raw", ["BR-ABC-26-00001", "brabc2600001"])
def test_a_recording_code_in_another_usual_form_is_kept_in_the_exact_one(raw):
    assert valid_isrc(raw) == "BRABC2600001"


@pytest.mark.parametrize("raw", BAD_ISRC)
def test_a_broken_recording_code_is_dropped_when_the_document_is_read(raw):
    doc = to_doc(replace(playlist("a"), items=(item("a", isrc="BRABC2600001"),)), "1001")
    assert from_doc(doc).items[0].isrc == valid_isrc("BRABC2600001") == "BRABC2600001"

    doc["items"][0]["isrc"] = raw
    assert from_doc(doc).items == (item("a"),)


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        ("  Festa \n de  sexta ", "Festa de sexta"),
        ("a", None),
        ("x" * 50, "x" * 50),
        ("x" * 51, None),
        ("\u202e\u200b\u3164a", None),
        (None, None),
        (["Festa"], None),
    ],
)
def test_the_name_keeps_only_what_can_be_seen(raw, name):
    assert clean_name(raw) == name


def test_the_name_of_a_copy_and_of_an_import_fits():
    assert copy_name("Festa", ["festa", "FESTA (2)"]) == "Festa (3)"
    assert copy_name("x" * 50, ["x" * 50]) == "x" * 46 + " (2)"
    assert (fit_name("x" * 80, "Lista"), fit_name("\u200b", "Lista"), fit_name(None, "Lista")) == (
        "x" * 50,
        "Lista",
        "Lista",
    )


@pytest.mark.parametrize("value", [{"$gt": 0}, True, "1", 1.0, 0, -1, None, [1], 10**10])
def test_the_version_is_only_an_integer(value):
    assert not is_rev(value)


def test_the_document_goes_and_comes_back_and_what_is_broken_in_it_is_left_out():
    whole = Playlist("0" * 16, "Festa", (item("a", cover_url="https://i.ytimg.com/a"), item("b")), 3, 10, 20)
    doc = to_doc(whole, "1001")
    assert (doc["owner"], "cover_url" in doc["items"][1]) == ("1001", False)
    assert from_doc(doc) == whole

    doc["items"] += ["lixo", {"item_id": {"$ne": 1}}, {"item_id": IDS["c"], "title": 5, "duration_ms": -1}]
    assert from_doc(doc).items[2:] == (Item(IDS["c"], "", "", "", None, "", None),)
    assert from_doc({**doc, "rev": {"$gt": 0}}) is None


@pytest.mark.parametrize(
    ("config", "limits"),
    [
        ({}, Limits(25, 200)),
        ({"MAX_USER_PLAYLISTS": 5, "MAX_PLAYLIST_ITEMS": 10}, Limits(5, 10)),
        ({"MAX_USER_PLAYLISTS": 0, "MAX_PLAYLIST_ITEMS": -1}, Limits(1, 1)),
        ({"MAX_USER_PLAYLISTS": 10**6, "MAX_PLAYLIST_ITEMS": 10**6}, Limits(100, 500)),
    ],
)
def test_the_limits_stay_inside_what_the_database_takes(config, limits):
    assert limits_of(config) == limits


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("  <b>\x00a\u202e ", "<b> a"), ("🎵" * 160, "🎵" * 160), ("a" * 161, None), (None, None), ("", "")],
)
def test_playlist_description(raw, expected):
    assert clean_description(raw) == expected
