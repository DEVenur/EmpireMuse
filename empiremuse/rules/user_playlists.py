"""As playlists de cada pessoa (contrato do player, I6): o documento, os limites e as mudanças. Regra pura.

O documento vem do banco, então é lido como texto de fora: o que não tem a forma certa sai e nada dele decide o que o bot toca. Quem toca
passa cada ``url`` de novo por ``rules/player_links``. ``rev`` começa em 1 e sobe a cada mudança.

As favoritas (a estrela) são uma playlist comum, uma por pessoa, com nome fixo e cada música uma vez só. Fora do banco o id delas é a
palavra ``favorites``; o do banco (``favorites_key``) sai do id da pessoa e por isso a identificaria: só ``utils/user_playlists`` o usa.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any, NamedTuple, Optional, Union

from empiremuse.rules.isrc import valid_isrc
from empiremuse.rules.player_links import read_track_link
from empiremuse.rules.text import visible_text

NAME_MIN, NAME_MAX = 2, 50
DEFAULT_PLAYLISTS, MAX_PLAYLISTS = 25, 100
DEFAULT_ITEMS, MAX_ITEMS = 200, 500  # o documento inteiro tem de caber no do MongoDB (16 MiB) com folga
MAX_OPS = 50
REV_MAX = 10**9
AT_MAX = 253_402_300_799_999  # o fim do ano 9999, a última data que se escreve
FAVORITES, FAVORITES_NAME = "favorites", "Minhas favoritas"

_ID = re.compile(r"[0-9a-f]{16}", re.ASCII)
_OPTIONAL = ("cover_url", "isrc")  # sem valor, não vão para o documento
_TEXTS = ("source", "title", "author", "url")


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
    isrc: Optional[str] = None  # o código da gravação, só para achar a mesma música ao tocar: nunca vai para a tela


@dataclass(frozen=True)
class Playlist:
    id: str
    name: str
    items: tuple[Item, ...]
    rev: int  # 0: as favoritas antes da primeira estrela, que não estão no banco
    created_at: int  # epoch em milissegundos, como ``updated_at``
    updated_at: int
    description: str = ""

    @property
    def favorites(self) -> bool:
        return self.id == FAVORITES


NO_FAVORITES = Playlist(FAVORITES, FAVORITES_NAME, (), 0, 0, 0)


class Limits(NamedTuple):
    playlists: int = DEFAULT_PLAYLISTS
    items: int = DEFAULT_ITEMS


class Rename(NamedTuple):
    name: str
    description: Optional[str] = None


class Add(NamedTuple):
    item: Item
    before_id: Optional[str] = None  # ``None``: o fim


class Remove(NamedTuple):
    item_id: str


class Move(NamedTuple):
    item_id: str
    before_id: Optional[str]  # ``None``: o fim


Op = Union[Rename, Add, Remove, Move]


class Removed(NamedTuple):
    item: Item
    before_id: Optional[str]  # a música que vinha depois dela quando ela saiu; ``None``: era a última


class Changed(NamedTuple):
    """A playlist depois das mudanças e o que saiu dela, na ordem em que saiu."""

    playlist: Playlist
    removed: tuple[Removed, ...] = ()


class PlaylistFull(Exception):
    """A mudança passa do limite de músicas."""


class ItemMissing(Exception):
    """A mudança fala de uma música que a playlist não tem. ``field``: o campo do pedido que a trouxe."""

    def __init__(self, field: str = "item_id") -> None:
        super().__init__("item missing")
        self.field = field


def favorites_key(owner: Union[int, str]) -> str:
    """O ``_id`` das favoritas no banco. Sai do id público da pessoa: nunca vai para resposta, caminho ou log."""
    return hashlib.sha256(f"{FAVORITES}:{owner}".encode()).hexdigest()[:16]


def new_id() -> str:
    return secrets.token_hex(8)


def is_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def is_playlist_id(value: Any) -> bool:
    """O id como a API o recebe: o de uma playlist comum ou a palavra das favoritas."""
    return value == FAVORITES or is_id(value)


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


def clean_description(raw: Any) -> Optional[str]:
    """Texto simples. A string vazia apaga a descrição."""
    return visible_text(raw) if isinstance(raw, str) and len(raw) <= 160 else None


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
        valid_isrc(raw.get("isrc")),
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
        doc["_id"],
        name,
        tuple(items.values()),
        doc["rev"],
        created,
        _instant(doc.get("updated_at")) or created,
        clean_description(doc.get("description")) or "",
    )


def _has_its_texts(raw: Mapping[str, Any]) -> bool:
    """Todo texto da música é mesmo um texto: o que não é seria lido como vazio."""
    return all(isinstance(raw.get(name), str) for name in _TEXTS) and isinstance(raw.get("cover_url") or "", str)


def favorites_from_doc(doc: Any) -> Optional[Playlist]:
    """As favoritas do documento; ``None`` se ele está estragado: regravá-lo perderia o que não foi lido."""
    playlist = from_doc(doc)
    if playlist is None or not isinstance(doc.get("items"), list) or len(playlist.items) != len(doc["items"]):
        return None
    if not all(map(_has_its_texts, doc["items"])):
        return None
    return replace(playlist, id=FAVORITES, name=FAVORITES_NAME)


def to_doc(playlist: Playlist, owner: str) -> dict[str, Any]:
    items = [
        {name: value for name, value in asdict(item).items() if name not in _OPTIONAL or value}
        for item in playlist.items
    ]
    return {
        "_id": favorites_key(owner) if playlist.favorites else playlist.id,
        "owner": owner,
        "name": playlist.name,
        "description": playlist.description,
        "items": items,
        "rev": playlist.rev,
        "created_at": playlist.created_at,
        "updated_at": playlist.updated_at,
    }


# ---------------------------------------------------------------------- mudanças


def song_link(item: Item) -> Optional[str]:
    """O link que diz se duas músicas guardadas são a mesma; ``None`` no que não vale mais."""
    link = read_track_link(item.url)
    return link.url if link is not None else None


def holding(playlist: Playlist, link: str) -> Optional[str]:
    """O id, nesta playlist, da música com este link. O guardado já está na forma final, então quase sempre basta comparar."""
    same = next((item.item_id for item in playlist.items if item.url == link), None)
    return same or next((item.item_id for item in playlist.items if song_link(item) == link), None)


def _place(items: list[Item], item_id: Optional[str], field: str = "item_id") -> int:
    if item_id is None:
        return len(items)
    for index, item in enumerate(items):
        if item.item_id == item_id:
            return index
    raise ItemMissing(field)


def _put(items: list[Item], op: Add, limit: int) -> Item:
    """A música volta com o id que tinha, se ele está livre: desfazer várias, da última à primeira, acha o lugar de cada uma."""
    if len(items) >= limit:
        raise PlaylistFull
    place = _place(items, op.before_id, "before_id")
    taken = any(item.item_id == op.item.item_id for item in items)
    items.insert(place, new := replace(op.item, item_id=new_id()) if taken else op.item)
    return new


def _take(items: list[Item], item_id: str) -> Removed:
    place = _place(items, item_id)
    item = items.pop(place)
    return Removed(item, items[place].item_id if place < len(items) else None)


def _move(items: list[Item], op: Move) -> None:
    place = _place(items, op.item_id)
    if op.item_id != op.before_id:  # antes dela mesma: fica onde está
        moved = items.pop(place)
        items.insert(_place(items, op.before_id, "before_id"), moved)


def apply_ops(playlist: Playlist, ops: Sequence[Op], limit: int) -> Changed:
    """``playlist`` com todas as mudanças, na ordem, ou nenhuma (exceção).

    O limite vale para o resultado de cada ``Add``: quem já está acima dele (a configuração baixou) só não acrescenta. Nas favoritas, pôr
    a música que já está nelas não muda nada.
    """
    description = playlist.description
    name, items, removed = playlist.name, list(playlist.items), []
    links = {item.item_id: song_link(item) for item in items} if playlist.favorites else {}
    for op in ops:
        if isinstance(op, Rename):
            name = op.name
            if op.description is not None:
                description = op.description
        elif isinstance(op, Add):
            link = song_link(op.item) if playlist.favorites else None
            if link is not None and link in links.values():
                continue
            links[_put(items, op, limit).item_id] = link
        elif isinstance(op, Remove):
            removed.append(_take(items, op.item_id))
            links.pop(op.item_id, None)
        else:
            _move(items, op)
    return Changed(replace(playlist, name=name, description=description, items=tuple(items)), tuple(removed))


def star_ops(favorites: Playlist, item: Item, on: bool) -> list[Op]:
    """Pôr ou tirar a estrela da música de ``item``; tirar leva todas as que têm o link dela."""
    if on:
        return [Add(item)]
    link = song_link(item)
    return [Remove(kept.item_id) for kept in favorites.items if link is not None and song_link(kept) == link]
