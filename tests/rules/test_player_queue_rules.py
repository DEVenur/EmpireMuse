"""As regras puras da fila: quantas músicas ainda cabem (PT-21) e o que o desfazer devolve."""

from types import SimpleNamespace as NS

import pytest

from empiremuse.player.queue_rules import MAX_QUEUE_TECHNICAL, Undo, owns, placed, queue_room, restore

pytestmark = pytest.mark.critical


@pytest.mark.parametrize(
    ("length", "option", "owner", "room"),
    [
        (1999, 0, False, 1),  # opção em 0 = só o teto técnico
        (2000, 0, False, 0),
        (0, 5000, False, 2000),
        (10, 10, False, 0),
        (10, 10, True, 1990),  # o dono só não tem a opção
        (2000, 10, True, 0),
        (12, 10, False, 0),
    ],
)
def test_how_many_songs_still_fit(length, option, owner, room):
    assert MAX_QUEUE_TECHNICAL == 2000 and queue_room(length, option, owner=owner) == room


@pytest.mark.parametrize(
    ("requester", "autoplay", "own"), [(1, False, True), (2, False, False), (1, True, False)], ids=str
)
def test_a_song_belongs_to_who_asked_for_it_and_a_suggestion_to_nobody(requester, autoplay, own):
    assert owns(NS(requester=requester, autoplay=autoplay), 1) is own


def tracks(names):
    return [NS(unique_id=name) for name in names]


def ids(items):
    return "".join(t.unique_id for t in items)


@pytest.mark.parametrize(
    ("queue", "taken", "added", "room", "expected", "counts"),
    [
        ("bd", [(0, "a"), (2, "c")], "", 9, "abcd", (2, 0)),
        ("", [(3, "a"), (7, "b")], "", 9, "ab", (2, 0)),  # posições além do fim: no fim, na ordem
        ("xay", [(0, "b"), (1, "c")], "xy", 9, "bca", (2, 0)),  # as que o pedido pôs saem; a que veio depois fica
        ("d", [(0, "a"), (1, "b"), (2, "c")], "", 2, "abd", (2, 1)),
        ("d", [(0, "a")], "", 0, "d", (0, 1)),
        ("xy", [(0, "a"), (1, "b")], "xy", 0, "ab", (2, 0)),  # o lugar das que saem conta
        ("ab", [(0, "a")], "", 9, "ab", (0, 0)),  # já voltou para a fila
    ],
)
def test_undo_puts_the_songs_back_where_they_were_up_to_the_ceiling(queue, taken, added, room, expected, counts):
    undo = Undo("id", 1, 0.0, 0, tuple((pos, *tracks(name)) for pos, name in taken), added=frozenset(added))
    items, back, skipped = restore(tracks(queue), undo, room)
    assert (ids(items), (back, skipped)) == (expected, counts)


@pytest.mark.parametrize(
    ("chosen", "index", "expected"),
    [("c", 0, "cabd"), ("a", 3, "bcda"), ("bd", 0, "bdac"), ("b", 99, "acdb"), ("b", 1, "abcd")],
)
def test_the_chosen_songs_go_together_to_the_place_counted_without_them(chosen, index, expected):
    assert ids(placed(tracks("abcd"), set(chosen), index)) == expected
