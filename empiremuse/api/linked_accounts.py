"""O que as rotas das contas ligadas compartilham: o banco, as listagens e os consentimentos em andamento (contrato do player, I7)."""

from __future__ import annotations

import hashlib
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple, Optional

from empiremuse.panel.oauth import make_pkce_pair
from empiremuse.player.linked_lists import LinkedLists
from empiremuse.utils.expiring import ExpiringCache
from empiremuse.utils.user_connections import UserConnections

CONSENT_TTL_S = 10 * 60
MAX_CONSENTS = 10_000
STATE_BYTES = 32


class _Consent(NamedTuple):
    user_id: int
    state: str
    code_verifier: str


class Consents:
    """O ``state`` e o verificador do PKCE de cada consentimento, só na memória: uso único, 10 minutos e um por sessão do painel.

    A chave é o resumo do token da sessão: a volta do Discord só vale na sessão que saiu para ele (PT-34)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._open: ExpiringCache[str, _Consent] = ExpiringCache(MAX_CONSENTS, CONSENT_TTL_S, timer=clock)

    def start(self, session_token: str, user_id: int) -> tuple[str, str]:
        """``(state, code_challenge)``; o consentimento anterior da mesma sessão deixa de valer."""
        verifier, challenge = make_pkce_pair()
        state = secrets.token_urlsafe(STATE_BYTES)
        self._open[_session_key(session_token)] = _Consent(user_id, state, verifier)
        return state, challenge

    def finish(self, session_token: str, state: str) -> Optional[str]:
        """O verificador, uma vez só. O ``state`` errado não gasta o certo: um link forjado não derruba o consentimento da pessoa."""
        key = _session_key(session_token)
        consent = self._open.get(key)
        if consent is None or not secrets.compare_digest(consent.state.encode(), state.encode()):
            return None
        del self._open[key]
        return consent.code_verifier

    def forget_user(self, user_id: int) -> None:
        self._open.expire()  # o vencido não aparece na lista abaixo
        for key in [key for key, consent in list(self._open.items()) if consent.user_id == user_id]:
            self._open.pop(key, None)

    def forget_all(self) -> None:
        self._open.clear()


def _session_key(session_token: str) -> str:
    return hashlib.sha256(f"connections-consent/{session_token}".encode()).hexdigest()


@dataclass(frozen=True)
class LinkedAccounts:
    store: UserConnections
    lists: LinkedLists
    consents: Consents

    def forget_user(self, user_id: int) -> None:
        """O apagamento de dados e o banimento: nada da pessoa fica na memória, e a leitura em curso para."""
        self.consents.forget_user(user_id)
        self.lists.forget_user(user_id)

    def forget_all(self) -> None:
        self.consents.forget_all()
        self.lists.forget_all()
