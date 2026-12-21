"""As contas do YouTube e do Spotify que a pessoa ligou ao Discord (contrato do player, I7): o que fica guardado e por quanto tempo.
Regra pura.

Do que o Discord devolve só passa a conta que a própria pessoa já mostra a todos: verificada, não revogada e visível. O resto (inclusive as
contas de outros serviços) nunca sai de ``from_discord``. Uma conta por serviço: a primeira que o Discord lista.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from typing import Any, Optional

from empiremuse.rules.spotify_links import valid_user_id
from empiremuse.rules.text import clean_track_name

YOUTUBE, SPOTIFY = "youtube", "spotify"
TYPES = (YOUTUBE, SPOTIFY)
KEEP_DAYS = 180  # sem uso
NAME_MAX = 100
VISIBLE_TO_EVERYONE = 1  # ``visibility`` do objeto Connection do Discord
AT_MAX = 253_402_300_799_999  # o fim do ano 9999, a última data que se escreve

_CHANNEL = re.compile(r"UC[A-Za-z0-9_-]{22}", re.ASCII)


@dataclass(frozen=True)
class Connection:
    type: str
    id: str  # o canal do YouTube ou o perfil do Spotify
    name: str
    linked_at: int  # epoch em milissegundos
    last_used_day: str  # o dia em UTC, ``AAAA-MM-DD``: a hora não interessa


def valid_account(type_: Any, id_: Any) -> bool:
    if type_ == YOUTUBE:
        return isinstance(id_, str) and _CHANNEL.fullmatch(id_) is not None
    return type_ == SPOTIFY and valid_user_id(id_)


def utc_day(now: float) -> date:
    return datetime.fromtimestamp(now, UTC).date()


def from_discord(raw: Sequence[Any], now: float) -> tuple[Connection, ...]:
    """As contas que podem ser guardadas, na ordem de ``TYPES``."""
    found: dict[str, Connection] = {}
    for item in raw:
        if not isinstance(item, dict) or item.get("verified") is not True or item.get("revoked", False) is not False:
            continue
        visibility, type_, id_ = item.get("visibility"), item.get("type"), item.get("id")
        if visibility is True or visibility != VISIBLE_TO_EVERYONE or not valid_account(type_, id_):
            continue
        name = clean_track_name(item.get("name"), 1, NAME_MAX) or str(id_)
        found.setdefault(str(type_), Connection(str(type_), str(id_), name, int(now * 1000), utc_day(now).isoformat()))
    return tuple(found[type_] for type_ in TYPES if type_ in found)


def _day(value: Any) -> Optional[date]:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def expired(entry: Any, today: date) -> bool:
    """Passou de ``KEEP_DAYS`` sem uso; sem um dia legível não há como contar, e a conta sai."""
    used = _day(entry.get("last_used_day")) if isinstance(entry, dict) else None
    return used is None or (today - used).days >= KEEP_DAYS


def entries_of(doc: Any) -> list[Any]:
    entries = doc.get("connections") if isinstance(doc, dict) else None
    return entries if isinstance(entries, list) else []


def from_doc(doc: Any, today: date) -> tuple[Connection, ...]:
    """As contas do documento que ainda valem; o que não tem a forma certa fica de fora (o banco é lido como texto de fora)."""
    found: dict[str, Connection] = {}
    for entry in entries_of(doc):
        if expired(entry, today) or not valid_account(entry.get("type"), entry.get("id")):
            continue
        name, linked_at = clean_track_name(entry.get("name"), 1, NAME_MAX), entry.get("linked_at")
        if name is None or not isinstance(linked_at, int) or not 0 <= linked_at <= AT_MAX:
            continue
        found.setdefault(entry["type"], Connection(entry["type"], entry["id"], name, linked_at, entry["last_used_day"]))
    return tuple(found[type_] for type_ in TYPES if type_ in found)


def to_entries(connections: Sequence[Connection]) -> list[dict[str, Any]]:
    return [asdict(connection) for connection in connections]


def used_on(connection: Connection, today: date) -> Connection:
    return replace(connection, last_used_day=today.isoformat())
