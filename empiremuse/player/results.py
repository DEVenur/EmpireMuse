"""O que entra e sai do ``PlayerControlService``: valores, nunca uma Interaction, um canal ou um id de player vindo do cliente."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Union


@dataclass(frozen=True)
class Actor:
    """Quem age. ``surface``: ``command``, ``button``, ``panel`` ou ``activity``. ``guild_id``: o servidor do comando ou da sessão;
    ``None`` no painel (decide a voz vista pelos gateways)."""

    user_id: int
    surface: str = "command"
    guild_id: Optional[int] = None


@dataclass(frozen=True)
class Done:
    track_id: Optional[str]
    queue_version: Optional[str]
    dj_granted: bool = False
    fields: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Voted:
    action: str
    votes: int
    needed: int
    passed: bool = False


@dataclass(frozen=True)
class Refused:
    code: str
    fields: dict[str, Any] = field(default_factory=dict)


Result = Union[Done, Voted, Refused]
