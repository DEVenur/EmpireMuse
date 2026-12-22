"""Corpos das rotas de playlists (contrato do player, I6): tipo e forma conferidos antes do banco e da rede.

``rev`` é só um inteiro: um objeto no lugar dele viraria operador do MongoDB. Um campo que o esquema não tem é recusado, não ignorado.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, NamedTuple, Optional, Union

from empiremuse.api.errors import validation_failed
from empiremuse.api.writes_player import MAX_REFS, PLACE, Check, Placement, Schema, checked, is_ref, placement_of
from empiremuse.rules.user_playlists import (
    MAX_OPS,
    Move,
    Remove,
    Rename,
    clean_description,
    clean_name,
    is_id,
    is_playlist_id,
    is_rev,
)

MAX_TRACK_IDS = 200  # uma página da fila


class ByRef(NamedTuple):
    """Uma música que a pessoa achou, ou uma que ela tirou de uma playlist."""

    ref: str


class ByTrack(NamedTuple):
    """Uma música da call em que a pessoa está."""

    track_id: str


class BySaved(NamedTuple):
    """Uma música de uma playlist da pessoa."""

    playlist_id: str
    item_id: str


Song = Union[ByRef, ByTrack, BySaved]


class AddSong(NamedTuple):
    """Quem troca o que a tela mandou pela ficha da música é o handler."""

    song: Song
    before_id: Optional[str]


Asked = Union[Rename, AddSong, Remove, Move]


class Star(NamedTuple):
    on: bool
    song: Song


class Checked(NamedTuple):
    """As músicas de que a tela quer saber se têm estrela."""

    track_ids: tuple[str, ...]
    refs: tuple[str, ...]


class Play(NamedTuple):
    items: Optional[tuple[str, ...]]  # ``None``: a playlist inteira
    placement: Placement


def _is_name(value: Any) -> bool:
    return clean_name(value) is not None


def _rename(args: Mapping[str, Any]) -> Rename:
    return Rename(clean_name(args["name"]) or "", clean_description(args.get("description")))


def _is_place(value: Any) -> bool:
    return value is None or is_id(value)


def _is_saved(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and value.keys() == {"playlist_id", "item_id"}
        and is_playlist_id(value["playlist_id"])
        and is_id(value["item_id"])
    )


def _ids(check: Check, least: int, most: int) -> Check:
    """Uma lista de ``least`` a ``most`` ids, nenhum repetido."""
    return lambda value: (
        isinstance(value, list)
        and least <= len(value) <= most
        and all(map(check, value))
        and len(set(value)) == len(value)
    )


SONG: dict[str, Check] = {"ref": is_ref, "track_id": is_ref, "from": _is_saved}


def _song(args: Mapping[str, Any]) -> Song:
    """A música pedida, por exatamente uma das três formas."""
    given = [name for name in SONG if name in args]
    if len(given) != 1:
        raise validation_failed(*sorted(given or SONG))
    if "ref" in args:
        return ByRef(args["ref"])
    if "track_id" in args:
        return ByTrack(args["track_id"])
    return BySaved(args["from"]["playlist_id"], args["from"]["item_id"])


CREATE = Schema({"name": _is_name}, {"description": lambda value: clean_description(value) is not None})
STAR = Schema({"on": lambda value: isinstance(value, bool)}, SONG)
HAS_ITEM = Schema({}, SONG)
CHECK = Schema({}, {"track_ids": _ids(is_ref, 0, MAX_TRACK_IDS), "refs": _ids(is_ref, 0, MAX_REFS)})
PLAY = Schema({}, {**PLACE, "items": _ids(is_id, 1, MAX_REFS)})
REVISION = Schema({"rev": is_rev}, {})
CHANGE = Schema({"rev": is_rev, "ops": lambda value: isinstance(value, list) and 1 <= len(value) <= MAX_OPS}, {})

OPS: dict[str, tuple[Schema, Callable[[Mapping[str, Any]], Asked]]] = {
    "rename": (CREATE, _rename),
    "add": (Schema({}, {**SONG, "before_id": _is_place}), lambda args: AddSong(_song(args), args.get("before_id"))),
    "remove": (Schema({"item_id": is_id}, {}), lambda args: Remove(args["item_id"])),
    "move": (
        Schema({"item_id": is_id, "before_id": _is_place}, {}),
        lambda args: Move(args["item_id"], args["before_id"]),
    ),
}


def parse_create(body: Mapping[str, Any]) -> Rename:
    return _rename(checked(body, CREATE))


def parse_rev(body: Mapping[str, Any]) -> int:
    return checked(body, REVISION)["rev"]


def _op(raw: Any) -> Asked:
    name = raw.get("op") if isinstance(raw, dict) else None
    if not isinstance(name, str) or name not in OPS:
        raise validation_failed("op")
    schema, build = OPS[name]
    return build(checked({key: value for key, value in raw.items() if key != "op"}, schema))


def parse_change(body: Mapping[str, Any]) -> tuple[int, list[Asked]]:
    args = checked(body, CHANGE)
    return args["rev"], [_op(raw) for raw in args["ops"]]


def parse_star(body: Mapping[str, Any]) -> Star:
    args = checked(body, STAR)
    return Star(args["on"], _song(args))


def parse_check(body: Mapping[str, Any]) -> Checked:
    args = checked(body, CHECK)
    asked = Checked(tuple(args.get("track_ids", ())), tuple(args.get("refs", ())))
    if not any(asked):
        raise validation_failed("refs", "track_ids")
    return asked


def parse_has_item(query: Mapping[str, str]) -> Optional[Song]:
    """A música de que a tela quer saber em quais playlists já está; ``None``: ela só quer a lista. Na query o ``from`` é
    ``<playlist_id>.<item_id>``."""
    if not query:
        return None
    asked: dict[str, Any] = dict(query)
    if "from" in query:
        playlist_id, _, item_id = query["from"].partition(".")
        asked["from"] = {"playlist_id": playlist_id, "item_id": item_id}
    return _song(checked(asked, HAS_ITEM))


def parse_play(body: Mapping[str, Any]) -> Play:
    """Tocar uma playlist, ou só estas músicas dela, no fim da fila ou, com ``replace``, no lugar dela."""
    args = checked(body, PLAY)
    items = args.pop("items", None)
    return Play(tuple(items) if items is not None else None, placement_of(args))
