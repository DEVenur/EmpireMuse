"""O filtro de IP dos links que o Lavalink vai buscar (``/play``, pedido digitado, painel, favoritos e playlists importadas).

O Lavalink faz a requisição de dentro da rede do bot, então um link para ``127.0.0.1``, para a rede interna, para o endereço de metadados
da nuvem ou para o relay local das rádios seria um SSRF. Antes de o link chegar ao Lavalink o nome é resolvido AQUI e TODO endereço
precisa ser público (``rules.playlists.is_public_address``: recusa privado, loopback, link-local, CGNAT, reservado, multicast e IPv4
dentro de IPv6 mapeado, 6to4, Teredo e NAT64). Falha de DNS, tempo esgotado e resposta vazia recusam (falha fechada).

O log leva só o host (nunca a URL inteira, que pode ter credencial em ``?token=``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import threading
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import Executor, Future
from functools import partial
from queue import SimpleQueue
from typing import Any

from empiremuse.rules.playlists import is_public_address
from empiremuse.rules.urls import lavalink_target

logger = logging.getLogger(__name__)

RESOLVE_TIMEOUT_S = 5.0
RESOLVER_THREADS = 4


class _DaemonPool(Executor):
    """Uma fila com poucas threads ``daemon``. ``getaddrinfo`` não tem prazo que o Python controle, e a saída do interpretador espera as
    threads de um ``ThreadPoolExecutor``: um DNS pendurado segurava o encerramento e o reinício do bot."""

    def __init__(self, workers: int, name: str) -> None:
        self._jobs: SimpleQueue[tuple[Future[Any], Callable[[], Any]]] = SimpleQueue()
        self._workers, self._name = workers, name
        self._threads: list[threading.Thread] = []
        self._starting = threading.Lock()

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        future: Future[Any] = Future()
        self._jobs.put((future, partial(fn, *args, **kwargs)))
        with self._starting:
            if len(self._threads) < self._workers:
                thread = threading.Thread(target=self._work, name=f"{self._name}-{len(self._threads)}", daemon=True)
                thread.start()
                self._threads.append(thread)
        return future

    def _work(self) -> None:
        while True:
            future, job = self._jobs.get()
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(job())
            except BaseException as error:  # noqa: BLE001 - a falha é de quem espera o futuro
                future.set_exception(error)


# O DNS do sistema é bloqueante: roda numa fila PRÓPRIA e pequena, não no executor padrão do laço, onde um DNS lento seguraria o resto do bot
# (``asyncio.to_thread`` e demais). Se a fila enche, só este filtro espera.
_RESOLVER_POOL = _DaemonPool(RESOLVER_THREADS, "url-guard-dns")

# Os links guardados têm as suas: um DNS que não responde segura a thread por mais tempo que o prazo do filtro, e aqui não segura o ``/play``.
SAVED_LINK_THREADS = 2
_SAVED_LINK_POOL = _DaemonPool(SAVED_LINK_THREADS, "saved-link-dns")

Resolve = Callable[[str, int], Awaitable[Sequence[str]]]


def passing_dns_failure(cause: BaseException | None) -> bool:
    """O DNS não respondeu agora (prazo, servidor fora). "Nome não existe" é do nome."""
    if isinstance(cause, socket.gaierror):
        return cause.errno == socket.EAI_AGAIN
    return isinstance(cause, OSError)


class UnsafeUrl(Exception):
    """O link aponta (ou pode apontar) para fora da internet pública. ``host`` é só o nome do host, já em minúsculas."""

    def __init__(self, host: str = "") -> None:
        super().__init__("unsafe url")
        self.host = host


async def system_resolve(host: str, port: int) -> list[str]:
    """Todos os endereços (A e AAAA) que o sistema dá para o nome."""
    return await _look_up(_RESOLVER_POOL, host, port)


def saved_link_lookup(host: str, port: int) -> asyncio.Future[list[str]]:
    """A mesma consulta nas threads dos links guardados. O futuro só termina com a thread, mesmo que ninguém mais espere a resposta."""
    looking = _look_up(_SAVED_LINK_POOL, host, port)
    looking.add_done_callback(
        lambda ended: ended.cancelled() or ended.exception()
    )  # a falha sem ninguém esperando não vai ao log
    return looking


def _look_up(pool: Executor, host: str, port: int) -> asyncio.Future[list[str]]:
    def ask() -> list[str]:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return list(dict.fromkeys(str(info[4][0]) for info in infos))

    return asyncio.get_running_loop().run_in_executor(pool, ask)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def ensure_public_url(
    query: object, *, resolve: Resolve = system_resolve, timeout: float = RESOLVE_TIMEOUT_S
) -> None:
    """Levanta ``UnsafeUrl`` se ``query`` é um link http(s) que não resolve SÓ para endereços públicos. Texto que não é link passa."""
    target = lavalink_target(query)
    if target is None:
        return
    if target.refused:
        raise UnsafeUrl(target.host)
    host = target.host
    if _is_ip_literal(host):
        if not is_public_address(host):
            raise UnsafeUrl(host)
        return
    try:
        ascii_host = host.encode("idna").decode("ascii")
        addresses = list(await asyncio.wait_for(resolve(ascii_host, 0), timeout))
    except (OSError, UnicodeError, TimeoutError) as error:
        raise UnsafeUrl(host) from error
    if not addresses or not all(is_public_address(address) for address in addresses):
        raise UnsafeUrl(
            host
        )  # um nome que também aponta para dentro (rebinding por várias respostas) é recusado inteiro


def log_refusal(error: UnsafeUrl) -> None:
    """O aviso para o log: só o host."""
    logger.warning("Link recusado pelo filtro de IP [%s]", error.host or "?")
