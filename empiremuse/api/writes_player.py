"""Corpos das escritas do player (contrato do player, I2): um esquema por ``op``, com tipo e forma conferidos antes do serviço.

Nada aqui decide se a ação vale: isso é do ``PlayerControlService``. A pessoa, a call, o bot e quem pediu a música nunca vêm do corpo;
um campo que o esquema não tem é recusado, não ignorado.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Optional

from empiremuse.api.errors import validation_failed
from empiremuse.rules.panel_serialize import FIELD_NAME
from empiremuse.rules.radio_stations import valid_uuid

MAX_IDS = 50
MAX_REFS = 300  # uma lista inteira num pedido só: um lugar na fila e, com ``replace``, um desfazer (``REFS_PER_USER``)
MAX_INT = 10**9
LOOP_MODES = ("off", "current", "queue")

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
_VERSION = re.compile(r"[A-Za-z0-9_.-]{1,64}", re.ASCII)

Check = Callable[[Any], bool]


def _id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


is_ref = _id


def _id_or_null(value: Any) -> bool:
    return value is None or _id(value)


def _ids(value: Any) -> bool:
    return isinstance(value, list) and 1 <= len(value) <= MAX_IDS and all(map(_id, value))


def _version(value: Any) -> bool:
    return isinstance(value, str) and _VERSION.fullmatch(value) is not None


def _flag(value: Any) -> bool:
    return isinstance(value, bool)


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and abs(value) <= MAX_INT


def _position(value: Any) -> bool:
    return _integer(value) and value >= 0


def _station(value: Any) -> bool:
    """O uuid da estação (favorita) ou ``rb:<uuid>`` (em alta no diretório); nunca um endereço."""
    return isinstance(value, str) and valid_uuid(value.removeprefix("rb:"))


def _items(value: Any) -> bool:
    return (
        isinstance(value, list)
        and 1 <= len(value) <= MAX_REFS
        and all(isinstance(item, dict) and item.keys() == {"ref"} and _id(item["ref"]) for item in value)
    )


@dataclass(frozen=True)
class Schema:
    required: Mapping[str, Check]
    optional: Mapping[str, Check]


def _schema(optional: Optional[Mapping[str, Check]] = None, **required: Check) -> Schema:
    return Schema(required, optional or {})


SONG: dict[str, Check] = {"expected_track": _id_or_null}  # ``null``: nenhuma tocava
QUEUE: dict[str, Check] = {"expected_queue": _version}

ACTIONS: dict[str, Schema] = {
    "vote_skip": _schema(**SONG),
    "skip": _schema(**SONG),
    "back": _schema({"leave_radio": _flag, **QUEUE}, **SONG),
    "pause": _schema(**SONG),
    "resume": _schema(**SONG),
    "seek": _schema(position_ms=_position, **SONG),
    "volume": _schema(value=_integer),
    "loop": _schema(mode=lambda value: isinstance(value, str) and value in LOOP_MODES, **SONG),
    "autoplay": _schema(on=_flag),
    "queue_jump": _schema(track_id=_id, **SONG, **QUEUE),
    "queue_remove": _schema(track_ids=_ids),
    "queue_move": _schema(track_id=_id, before_id=_id_or_null, **QUEUE),
    "queue_shuffle": _schema(**QUEUE),
    "queue_clear": _schema(**QUEUE),
    "queue_undo": _schema(undo_id=_id),
    "radio_play": _schema(station=_station),
    "radio_leave": _schema(),
    "stop": _schema(**SONG),
}
PLACE: dict[str, Check] = {"replace": _flag, "leave_radio": _flag, "expected_queue": _version}
ENQUEUE = _schema({"now": _flag, **PLACE}, items=_items)


@dataclass(frozen=True)
class Placement:
    """Onde as músicas entram, com os nomes que ``enqueue`` usa."""

    now: bool = False
    replace: bool = False
    leave_radio: bool = False
    expected_queue: Optional[str] = None


@dataclass(frozen=True)
class Enqueue:
    refs: tuple[str, ...]
    placement: Placement


def checked(body: Mapping[str, Any], schema: Schema) -> dict[str, Any]:
    """Os valores do corpo, só se todos os campos são do esquema e têm a forma dele."""
    known = {**schema.required, **schema.optional}
    unknown = {name if FIELD_NAME.fullmatch(name) else "body" for name in body if name not in known}
    missing = {name for name in schema.required if name not in body}
    wrong = {name for name, check in known.items() if name in body and not check(body[name])}
    if problems := unknown | missing | wrong:
        raise validation_failed(*sorted(problems))
    return dict(body)


def parse_action(body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """A operação e os argumentos dela, com os nomes que o serviço usa."""
    op = body.get("op")
    if not isinstance(op, str) or op not in ACTIONS:
        raise validation_failed("op")
    args = checked({name: value for name, value in body.items() if name != "op"}, ACTIONS[op])
    if op == "queue_move":
        args["track_ids"] = [args.pop("track_id")]
    return op, args


def placement_of(args: Mapping[str, Any]) -> Placement:
    placement = Placement(**args)
    if placement.replace and placement.expected_queue is None:
        raise validation_failed("expected_queue")
    return placement


def parse_decision(body: Mapping[str, Any]) -> bool:
    """``POST /player/requests/{id}``: ``{approve}``."""
    return checked(body, _schema(approve=_flag))["approve"]


def parse_enqueue(body: Mapping[str, Any]) -> Enqueue:
    args = checked(body, ENQUEUE)
    refs = tuple(item["ref"] for item in args.pop("items"))
    if args.get("now") and (args.get("replace") or len(refs) != 1):
        raise validation_failed("now")
    return Enqueue(refs, placement_of(args))


QUERY_MIN, QUERY_MAX, MAX_ENGINES = 2, 120, 4
_LINK = re.compile(r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)


@dataclass(frozen=True)
class Search:
    text: str
    engines: tuple[str, ...]


def _query(value: Any) -> bool:
    """Só texto: um link vai para ``/player/resolve``."""
    return (
        isinstance(value, str)
        and QUERY_MIN <= len(value.strip()) <= QUERY_MAX
        and value.isprintable()
        and _LINK.search(value) is None
    )


def _engines(value: Any) -> bool:
    return (
        isinstance(value, list)
        and 1 <= len(value) <= MAX_ENGINES
        and all(map(_id, value))
        and len(set(value)) == len(value)
    )


SEARCH = _schema(q=_query, engines=_engines)
RESOLVE = _schema(url=lambda value: isinstance(value, str) and bool(value.strip()))


def parse_search(body: Mapping[str, Any]) -> Search:
    """O motor que não existe é recusado por quem busca, com o próprio código."""
    values = checked(body, SEARCH)
    return Search(values["q"].strip(), tuple(values["engines"]))


def parse_resolve(body: Mapping[str, Any]) -> str:
    """O texto do link; se ele serve quem diz é ``rules/player_links``."""
    return checked(body, RESOLVE)["url"]
