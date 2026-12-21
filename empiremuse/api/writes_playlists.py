"""Corpos das rotas de playlists (contrato do player, I6): tipo e forma conferidos antes do banco e da rede.

``rev`` é só um inteiro: um objeto no lugar dele viraria operador do MongoDB. Um campo que o esquema não tem é recusado, não ignorado.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, NamedTuple, Union

from empiremuse.api.errors import validation_failed
from empiremuse.api.writes_player import Schema, checked, is_ref
from empiremuse.rules.user_playlists import MAX_OPS, Move, Remove, Rename, clean_name, is_id, is_rev


class AddRef(NamedTuple):
    """Uma música que a pessoa achou; quem troca o ``ref`` pela ficha é o handler."""

    ref: str


Asked = Union[Rename, AddRef, Remove, Move]


def _is_name(value: Any) -> bool:
    return clean_name(value) is not None


def _rename(args: Mapping[str, Any]) -> Rename:
    return Rename(clean_name(args["name"]) or "")


CREATE = Schema({"name": _is_name}, {})
REVISION = Schema({"rev": is_rev}, {})
CHANGE = Schema({"rev": is_rev, "ops": lambda value: isinstance(value, list) and 1 <= len(value) <= MAX_OPS}, {})

OPS: dict[str, tuple[Schema, Callable[[Mapping[str, Any]], Asked]]] = {
    "rename": (CREATE, _rename),
    "add": (Schema({"ref": is_ref}, {}), lambda args: AddRef(args["ref"])),
    "remove": (Schema({"item_id": is_id}, {}), lambda args: Remove(args["item_id"])),
    "move": (
        Schema({"item_id": is_id, "before_id": lambda value: value is None or is_id(value)}, {}),
        lambda args: Move(args["item_id"], args["before_id"]),
    ),
}


def parse_name(body: Mapping[str, Any]) -> str:
    return clean_name(checked(body, CREATE)["name"]) or ""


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
