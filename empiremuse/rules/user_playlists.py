"""As playlists de cada pessoa (contrato do player, I6): o documento, os limites e as mudanças. Regra pura.

O documento vem do banco, então é lido como texto de fora: o que não tem a forma certa sai e nada dele decide o que o bot toca. Quem toca
passa cada ``url`` de novo por ``rules/player_links``. ``rev`` começa em 1 e sobe a cada mudança.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any, NamedTuple, Optional, Union

from empiremuse.rules.text import visible_text

NAME_MIN, NAME_MAX = 2, 50
DEFAULT_PLAYLISTS, MAX_PLAYLISTS = 25, 100
DEFAULT_ITEMS, MAX_ITEMS = 200, 500  # o documento inteiro tem de caber no do MongoDB (16 MiB) com folga
MAX_OPS = 50
REV_MAX = 10**9
AT_MAX = 253_402_300_799_999  # o fim do ano 9999, a última data que se escreve

_ID = re.compile(r"[0-9a-f]{16}", re.ASCII)


@dataclass(frozen=True)
class Item:
    """Uma música guardada: o que a tela mostra e o link da faixa. Nunca o link do áudio nem os dados do Lavalink."""

    item_id: str
    source: str
    title: str
    author: str
    duration_ms: Optional[int]  # ``None``: transmissão ao vivo
    url: str
    cover_url: Optional[str] = None


@dataclass(frozen=True)
class Playlist:
    id: str
    name: str
    items: tuple[Item, ...]
    rev: int
    created_at: int  # epoch em milissegundos, como ``updated_at``
    updated_at: int


class Limits(NamedTuple):
    playlists: int = DEFAULT_PLAYLISTS
    items: int = DEFAULT_ITEMS


class Rename(NamedTuple):
    name: str


class Add(NamedTuple):
    item: Item


class Remove(NamedTuple):
    item_id: str


class Move(NamedTuple):
    item_id: str
    before_id: Optional[str]  # ``None``: o fim


Op = Union[Rename, Add, Remove, Move]


class PlaylistFull(Exception):
    """A mudança passa do limite de músicas."""


class ItemMissing(Exception):
    """A mudança fala de uma música que a playlist não tem."""


def is_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def is_rev(value: Any) -> bool:
    """Só um inteiro: um objeto aqui viraria operador do MongoDB."""
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= REV_MAX


def limits_of(config: Mapping[str, Any]) -> Limits:
    """Os limites configurados, dentro do que o banco e a API aguentam (sem "ilimitado")."""

    def between(key: str, default: int, ceiling: int) -> int:
        return min(max(int(config.get(key, default)), 1), ceiling)

    return Limits(
        between("MAX_USER_PLAYLISTS", DEFAULT_PLAYLISTS, MAX_PLAYLISTS),
        between("MAX_PLAYLIST_ITEMS", DEFAULT_ITEMS, MAX_ITEMS),
    )


def clean_name(raw: Any) -> Optional[str]:
    """O nome só com o que aparece, ou ``None`` se o que sobra não tem de 2 a 50 caracteres."""
    if not isinstance(raw, str) or len(raw) > 4 * NAME_MAX:
        return None
    name = visible_text(raw)
    return name if NAME_MIN <= len(name) <= NAME_MAX else None


def fit_name(raw: Any, fallback: str) -> str:
    """O nome que veio de fora (o da lista importada), cortado para caber."""
    name = visible_text(str(raw or ""))[:NAME_MAX].strip()
    return name if len(name) >= NAME_MIN else fallback


def copy_name(name: str, taken: Sequence[str]) -> str:
    """``name`` com o primeiro número livre: ``Festa (2)``, ``Festa (3)``..."""
    used = {other.casefold() for other in taken}
    for number in range(2, len(used) + 3):
        suffix = f" ({number})"
        candidate = f"{name[: NAME_MAX - len(suffix)].rstrip()}{suffix}"
        if candidate.casefold() not in used:
            return candidate
    raise AssertionError("há sempre um número livre")


# ---------------------------------------------------------------------- documento


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _count(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _instant(value: Any) -> Optional[int]:
    at = _count(value)
    return at if at is not None and at <= AT_MAX else None


def _read_item(raw: Any) -> Optional[Item]:
    if not isinstance(raw, Mapping) or not is_id(raw.get("item_id")):
        return None
    return Item(
        raw["item_id"],
        _text(raw.get("source")),
        _text(raw.get("title")),
        _text(raw.get("author")),
        _count(raw.get("duration_ms")),
        _text(raw.get("url")),
        _text(raw.get("cover_url")) or None,
    )


def from_doc(doc: Any) -> Optional[Playlist]:
    """A playlist do documento; ``None`` se o ``_id`` ou o ``rev`` não servem (sem eles ninguém a muda nem a apaga pela API)."""
    if not isinstance(doc, Mapping) or not is_id(doc.get("_id")) or not is_rev(doc.get("rev")):
        return None
    raw = doc.get("items")
    items = {item.item_id: item for item in map(_read_item, raw if isinstance(raw, list) else ()) if item is not None}
    created = _instant(doc.get("created_at")) or 0
    name = fit_name(doc.get("name"), "Playlist")
    return Playlist(
        doc["_id"], name, tuple(items.values()), doc["rev"], created, _instant(doc.get("updated_at")) or created
    )


def to_doc(playlist: Playlist, owner: str) -> dict[str, Any]:
    items = [
        {name: value for name, value in asdict(item).items() if name != "cover_url" or value} for item in playlist.items
    ]
    return {
        "_id": playlist.id,
        "owner": owner,
        "name": playlist.name,
        "items": items,
        "rev": playlist.rev,
        "created_at": playlist.created_at,
        "updated_at": playlist.updated_at,
    }


# ---------------------------------------------------------------------- mudanças


def _place(items: list[Item], item_id: Optional[str]) -> int:
    if item_id is None:
        return len(items)
    for index, item in enumerate(items):
        if item.item_id == item_id:
            return index
    raise ItemMissing


def apply_ops(playlist: Playlist, ops: Sequence[Op], limit: int) -> Playlist:
    """``playlist`` com todas as mudanças, na ordem, ou nenhuma (exceção).

    O limite vale para o resultado de cada ``Add``: quem já está acima dele (a configuração baixou) só não acrescenta.
    """
    name, items = playlist.name, list(playlist.items)
    for op in ops:
        if isinstance(op, Rename):
            name = op.name
        elif isinstance(op, Add):
            if len(items) >= limit:
                raise PlaylistFull
            items.append(op.item)
        elif isinstance(op, Remove):
            del items[_place(items, op.item_id)]
        elif op.item_id != op.before_id:
            moved = items.pop(_place(items, op.item_id))
            items.insert(_place(items, op.before_id), moved)
        else:
            _place(items, op.item_id)  # antes dela mesma: fica onde está
    return replace(playlist, name=name, items=tuple(items))
