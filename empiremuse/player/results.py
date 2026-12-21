"""O que entra e sai do ``PlayerControlService``: valores, nunca uma Interaction, um canal ou um id de player vindo do cliente."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Union


@dataclass(frozen=True)
class Actor:
    """Quem age. ``surface``: ``command``, ``button``, ``panel`` ou ``activity``. ``guild_id``: o servidor do comando ou da sessão;
    ``None`` no painel (decide a voz vista pelos gateways). ``bot_id``: só comando e botão, o bot que eles já resolveram no servidor;
    nunca um valor vindo do cliente."""

    user_id: int
    surface: str = "command"
    guild_id: Optional[int] = None
    bot_id: Optional[int] = None


@dataclass(frozen=True)
class Done:
    """A ação foi feita. Lido depois do efeito: ``track_id`` e ``queue_version`` servem de expectativa para a próxima ação. ``pending``: o
    player ainda escolhe a música seguinte, então os dois vêm ``None``."""

    track_id: Optional[str]
    queue_version: Optional[str]
    dj_granted: bool = False
    fields: dict[str, Any] = field(default_factory=dict)
    pending: bool = False


@dataclass(frozen=True)
class Voted:
    """O voto contou. O estado é como o do ``Done``: a votação que passou pode ter trocado a música."""

    action: str
    votes: int
    needed: int
    passed: bool = False
    track_id: Optional[str] = None
    queue_version: Optional[str] = None
    pending: bool = False


@dataclass(frozen=True)
class Refused:
    code: str
    fields: dict[str, Any] = field(default_factory=dict)


Result = Union[Done, Voted, Refused]
