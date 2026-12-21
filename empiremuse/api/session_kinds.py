"""Qual sessão vale em qual rota (PT-01): cada handler declara ``session_kinds``, e o padrão é só a do painel.

A busca só olha a loja da Activity se o handler declara o tipo ``activity``. Uma rota nova sem declaração responde 401 a esse token.
"""

from __future__ import annotations

import re
from typing import Any, Collection, Optional

from empiremuse.panel.sessions import SESSION_ACTIVITY, SESSION_PANEL, Session

_SESSION_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,128}", re.ASCII)
PANEL_ONLY = frozenset({SESSION_PANEL})
PANEL_AND_ACTIVITY = frozenset({SESSION_PANEL, SESSION_ACTIVITY})


def _stores(ctx: Any, kinds: Collection[str]) -> list[Any]:
    stores = ((SESSION_PANEL, ctx.store), (SESSION_ACTIVITY, ctx.activity_store))
    return [store for kind, store in stores if kind in kinds]


def is_session_token(token: Any) -> bool:
    """O texto tem a forma de um token de sessão? Conferido antes de qualquer hash: o que vem do cliente pode ser qualquer coisa."""
    return isinstance(token, str) and _SESSION_TOKEN.fullmatch(token) is not None


def find_session(ctx: Any, token: str, fingerprint: str, kinds: Collection[str]) -> Optional[Session]:
    """A sessão do token nas lojas que a rota aceita; conta como uso."""
    found = (store.get_api(token, fingerprint) for store in _stores(ctx, kinds))
    return next((session for session in found if session is not None), None)


def peek_session(ctx: Any, id_hash: str, fingerprint: str, kinds: Collection[str]) -> Optional[Session]:
    """A mesma busca pelo hash do token e sem contar como uso (o socket aberto não renova a sessão)."""
    found = (store.peek_api(id_hash, fingerprint) for store in _stores(ctx, kinds))
    return next((session for session in found if session is not None), None)
