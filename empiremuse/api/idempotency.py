"""``Idempotency-Key`` das escritas (contrato T-456 §4 m4f): memória, processo único, relógio injetável.

O escopo é usuário + chave; a impressão guardada junto cobre método, caminho (servidor e rota) e o corpo. A mesma chave
com outra impressão, ou ainda em andamento, é ``409``: nunca devolve a resposta de outro escopo. Só respostas de sucesso
são guardadas; um erro (inclusive ``5xx``, que não diz se a escrita ocorreu) libera a chave para a nova tentativa, e a
versão esperada (CAS) impede que ela grave duas vezes. A resposta guardada leva dado da pessoa: a vencida sai da memória no prazo, também se
ninguém usar mais nenhuma chave. Uma escrita sem essa versão que parou depois de poder ter gravado fica
``unknown`` até vencer: a repetição é recusada em vez de gravar de novo. No teto global sai uma entrada fechada de quem tem mais
chaves guardadas: quem usa muitas não descarta as de quem usa poucas.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any, Callable, NamedTuple, Optional

TTL_SECONDS = 10 * 60
MAX_KEYS_PER_USER = 100
MAX_KEYS_TOTAL = 2000
MAX_STORED_BYTES = 32 * 1024
KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{8,64}", re.ASCII)
SUCCESS_BELOW = 300
SWEEP_LEAST_S = 1.0  # entre duas limpezas

Later = Callable[[float, Callable[[], None]], Any]  # chama a função daqui a tantos segundos


class Reply(NamedTuple):
    """Uma resposta pronta para sair (e, se for sucesso, para ser repetida): status e corpo JSON (``None`` = sem corpo)."""

    status: int
    body: Optional[dict[str, Any]]


class Ticket(NamedTuple):
    user_id: str
    key: str
    serial: int


class Claim(NamedTuple):
    replay: Optional[Reply]  # já respondida: repita
    ticket: Optional[Ticket]  # nova: execute e depois ``settle``


class IdempotencyConflict(Exception):
    """A chave já foi usada com outro pedido, ou o pedido original ainda está em andamento."""


class IdempotencyUnknown(IdempotencyConflict):
    """O pedido original parou no meio e pode ter valido."""


def request_fingerprint(method: str, path: str, body: Any, scope: str = "") -> str:
    """Método, caminho (que leva o servidor e a rota) e o corpo em JSON canônico: a ordem das chaves não importa. ``scope``: o servidor,
    nas rotas em que ele vem da sessão e não do caminho."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{method}\n{path}\n{scope}\n{canonical}".encode()).hexdigest()


@dataclass
class _Entry:
    fingerprint: str
    expires_at: float
    serial: int
    reply: Optional[Reply] = None  # ``None`` = em andamento ou ``unknown``
    unknown: bool = False


class IdempotencyStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic, later: Optional[Later] = None) -> None:
        """``later``: sem ele a vencida só sai da memória quando alguém usa outra chave."""
        self._clock, self._later = clock, later
        self._waiting = False  # a próxima limpeza já está marcada
        self._entries: OrderedDict[tuple[str, str], _Entry] = OrderedDict()  # em ordem de criação = de vencimento
        self._user_keys: dict[str, deque[str]] = {}
        self._serial = 0

    def claim(self, user_id: str, key: str, fingerprint: str) -> Claim:
        now = self._clock()
        self._sweep(now)
        entry = self._entries.get((user_id, key))
        if entry is not None:
            if entry.fingerprint == fingerprint and entry.unknown:
                raise IdempotencyUnknown
            if entry.fingerprint != fingerprint or entry.reply is None:
                raise IdempotencyConflict
            return Claim(entry.reply, None)
        self._make_room(user_id)
        self._serial += 1
        self._entries[(user_id, key)] = _Entry(fingerprint, now + TTL_SECONDS, self._serial)
        self._user_keys.setdefault(user_id, deque()).append(key)
        self._plan_sweep(now)
        return Claim(None, Ticket(user_id, key, self._serial))

    def settle(self, ticket: Ticket, reply: Optional[Reply], *, wrote: bool = False) -> None:
        """Fecha o pedido: guarda só o sucesso (e que caiba); qualquer outra coisa libera a chave ou, se ele pode ter gravado
        (``wrote``), a prende até vencer."""
        entry = self._entries.get((ticket.user_id, ticket.key))
        if entry is None or entry.serial != ticket.serial:
            return  # a vaga foi tomada (teto) ou venceu enquanto o pedido rodava
        if reply is None or reply.status >= SUCCESS_BELOW or _too_big(reply):
            entry.unknown = wrote
            if not wrote:
                self._drop((ticket.user_id, ticket.key))
            return
        entry.reply = reply

    def purge_user(self, user_id: str) -> None:
        """Descarta tudo do usuário (apagamento de dados): respostas guardadas e pedidos em andamento. Um pedido que fecha
        depois não encontra a entrada e não guarda nada."""
        for key in list(self._user_keys.get(user_id, ())):
            self._drop((user_id, key))

    def purge_all(self) -> None:
        """``hardreset``: descarta tudo, de todos (um pedido que fecha depois não encontra a entrada e não guarda nada)."""
        self._entries.clear()
        self._user_keys.clear()

    def _plan_sweep(self, now: float) -> None:
        """Marca uma limpeza para quando a mais antiga vence."""
        if self._later is None or self._waiting or not self._entries:
            return
        self._waiting = True
        self._later(max(next(iter(self._entries.values())).expires_at - now, SWEEP_LEAST_S), self._sweep_on_time)

    def _sweep_on_time(self) -> None:
        self._waiting = False
        now = self._clock()
        self._sweep(now)
        self._plan_sweep(now)

    def _sweep(self, now: float) -> None:
        while self._entries:
            oldest = next(iter(self._entries))
            if self._entries[oldest].expires_at > now:
                return
            self._drop(oldest)

    def _make_room(self, user_id: str) -> None:
        keys = self._user_keys.get(user_id)
        while keys and len(keys) >= MAX_KEYS_PER_USER:
            self._drop((user_id, keys[0]))
            keys = self._user_keys.get(user_id)
        while len(self._entries) >= MAX_KEYS_TOTAL:
            self._drop(self._victim(user_id))

    def _victim(self, user_id: str) -> tuple[str, str]:
        """A entrada que sai no teto global: a fechada mais antiga de quem tem mais chaves (no empate, de quem está pedindo). Um
        pedido em andamento só sai se não houver nenhuma fechada (descartá-lo deixaria a mesma chave executar duas vezes)."""
        closed = [key for key, entry in self._entries.items() if entry.reply is not None or entry.unknown]
        if not closed:
            return next(iter(self._entries))
        return max(closed, key=lambda key: (len(self._user_keys[key[0]]), key[0] == user_id))

    def _drop(self, entry_key: tuple[str, str]) -> None:
        self._entries.pop(entry_key, None)
        user_id, key = entry_key
        keys = self._user_keys.get(user_id)
        if keys is None:
            return
        if key in keys:
            keys.remove(key)
        if not keys:
            del self._user_keys[user_id]


def _too_big(reply: Reply) -> bool:
    return reply.body is not None and len(json.dumps(reply.body)) > MAX_STORED_BYTES
