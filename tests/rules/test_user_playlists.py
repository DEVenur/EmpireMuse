"""Regras puras das playlists de cada pessoa: nome, documento lido como texto de fora, limites e as mudanças de um pedido."""

import pytest

from empiremuse.rules.user_playlists import (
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
    clean_name,
    copy_name,
    fit_name,
    from_doc,
    is_rev,
    limits_of,
    to_doc,
)

pytestmark = pytest.mark.critical

IDS = {name: name * 16 for name in "abcdef"}


def item(name, **kw):
    return Item(IDS[name], "youtube", f"Música {name}", "Artista", 1000, f"https://example.com/{name}", **kw)


def playlist(names="abc"):
    return Playlist("0" * 16, "Festa", tuple(map(item, names)), 1, 10, 20)


def order(result):
    return "".join(entry.item_id[0] for entry in result.items)


@pytest.mark.parametrize(
    ("ops", "expected"),
    [
        ([Move(IDS["c"], IDS["a"])], "cab"),
        ([Move(IDS["a"], None)], "bca"),
        ([Move(IDS["b"], IDS["b"])], "abc"),
        ([Remove(IDS["b"]), Add(item("d")), Move(IDS["d"], IDS["a"])], "dac"),
    ],
)
def test_the_changes_apply_in_order(ops, expected):
    before = playlist()

    assert order(apply_ops(before, ops, 10)) == expected
    assert order(before) == "abc"


def test_one_change_that_does_not_fit_or_does_not_exist_undoes_the_request():
    with pytest.raises(ItemMissing):
        apply_ops(playlist(), [Rename("Outra"), Remove(IDS["f"])], 10)
    with pytest.raises(ItemMissing):
        apply_ops(playlist(), [Move(IDS["a"], IDS["f"])], 10)
    with pytest.raises(PlaylistFull):
        apply_ops(playlist(), [Add(item("d"))], 3)
    # acima do limite (a configuração baixou): tirar e renomear continuam valendo
    assert order(apply_ops(playlist(), [Remove(IDS["a"]), Rename("Outra")], 1)) == "bc"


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
