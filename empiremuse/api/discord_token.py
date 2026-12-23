"""O token do Discord vive só aqui: troca o ``code``, lê o que foi pedido e revoga em seguida, sem atrasar a resposta. Nunca é guardado
nem vai ao log."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Optional, TypeVar
from weakref import WeakSet

from empiremuse.api.errors import DISCORD_UNAVAILABLE, ApiError, validation_failed
from empiremuse.panel.oauth import DiscordOAuthClient, DiscordOAuthError

logger = logging.getLogger(__name__)

_CODE_REFUSED = 400  # só o 400 diz que o código é inválido, já usado ou vencido; 401 é o client OAuth recusado

REVOKE_ATTEMPTS = 2
REVOKE_CLOSE_WAIT_S = 2.0  # no encerramento, quanto se espera as revogações em curso antes de cancelar

_revocations: set[asyncio.Task[None]] = set()  # as revogações em curso: a referência impede que a tarefa suma no meio

_reads: set[asyncio.Future[None]] = set()
_closed: WeakSet[asyncio.AbstractEventLoop] = WeakSet()

T = TypeVar("T")


async def read_with_code(
    oauth: DiscordOAuthClient,
    code: str,
    verifier: str,
    read: Callable[[str], Awaitable[T]],
    *,
    redirect_uri: Optional[str] = None,
) -> T:
    """O que ``read`` leu com o token do ``code``. A revogação sai mesmo se a leitura falhar, numa tarefa à parte: quem espera o login
    desiste antes das novas tentativas dela."""
    loop = asyncio.get_running_loop()
    if loop in _closed:
        raise ApiError(502, DISCORD_UNAVAILABLE)
    finished = loop.create_future()
    _reads.add(finished)
    access_token = None
    try:
        try:
            access_token = await oauth.exchange_code(code, verifier, redirect_uri=redirect_uri)
        except DiscordOAuthError as error:
            if error.status == _CODE_REFUSED:
                logger.warning("API do painel externo: o Discord recusou o código: %s", error)
                raise validation_failed("code") from None
            logger.error("API do painel externo: falha na troca do código com o Discord: %s", error)
            raise ApiError(502, DISCORD_UNAVAILABLE) from None
        try:
            return await read(access_token)
        except DiscordOAuthError as error:
            logger.warning("API do painel externo: falha ao ler os dados da conta no Discord: %s", error)
            raise ApiError(502, DISCORD_UNAVAILABLE) from None
    finally:
        _reads.discard(finished)
        finished.set_result(None)
        if access_token and loop in _closed:
            logger.warning("API do painel externo: token do Discord sem revogar após o prazo de encerramento")
        elif access_token:
            task = asyncio.create_task(_revoke(oauth, access_token))
            _revocations.add(task)
            task.add_done_callback(_revocation_ended)


def _revocation_ended(task: asyncio.Task[None]) -> None:
    _revocations.discard(task)
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.warning("API do painel externo: a revogação do token do Discord falhou (%s)", type(error).__name__)


def pending_revocations() -> frozenset[asyncio.Task[None]]:
    return frozenset(_revocations)


async def close_revocations(wait_s: float = REVOKE_CLOSE_WAIT_S) -> None:
    """No encerramento: espera um pouco as revogações em curso e cancela o que sobrar."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s
    # O listener já parou, mas uma conexão aberta pode estar trocando o código ou lendo a conta.
    while pending := _reads | _revocations:
        # Outro login pode terminar durante a espera. Todos dividem o mesmo prazo.
        await asyncio.wait(pending, timeout=max(0, deadline - loop.time()))
        if loop.time() >= deadline:
            break

    _closed.add(loop)
    if _reads:
        logger.warning("API do painel externo: %d leitura(s) do Discord pendente(s) no encerramento", len(_reads))
    late = {task for task in _revocations if not task.done()}
    if late:
        for task in late:
            task.cancel()
        # Dá ao cancelamento uma volta do loop, sem reabrir o prazo nem esperar indefinidamente.
        await asyncio.wait(late, timeout=0)
        for task in _revocations - late:
            if not task.done():
                task.cancel()
                late.add(task)
        logger.warning("API do painel externo: %d token(s) do Discord sem revogar no encerramento", len(late))


async def _revoke(oauth: DiscordOAuthClient, access_token: str) -> None:
    for attempts_left in reversed(range(REVOKE_ATTEMPTS)):
        try:
            await oauth.revoke(access_token)
            return
        except DiscordOAuthError as error:
            passing = error.status is None or error.status >= 500  # sem resposta, ou falha do lado do Discord
            if passing and attempts_left:
                continue
            logger.warning("API do painel externo: não foi possível revogar o token do Discord: %s", error)
            return
