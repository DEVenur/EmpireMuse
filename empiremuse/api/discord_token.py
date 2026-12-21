"""O token do Discord vive só aqui: troca o ``code``, lê o que foi pedido e revoga na hora. Nunca é guardado nem vai ao log."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Optional, TypeVar

from empiremuse.api.errors import DISCORD_UNAVAILABLE, ApiError, validation_failed
from empiremuse.panel.oauth import DiscordOAuthClient, DiscordOAuthError

logger = logging.getLogger(__name__)

_CODE_REFUSED = 400  # só o 400 diz que o código é inválido, já usado ou vencido; 401 é o client OAuth recusado

REVOKE_ATTEMPTS = 2

T = TypeVar("T")


async def read_with_code(
    oauth: DiscordOAuthClient,
    code: str,
    verifier: str,
    read: Callable[[str], Awaitable[T]],
    *,
    redirect_uri: Optional[str] = None,
) -> T:
    """O que ``read`` leu com o token do ``code``. A revogação sai mesmo se a leitura falhar."""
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
        if access_token:
            await _revoke(oauth, access_token)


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
