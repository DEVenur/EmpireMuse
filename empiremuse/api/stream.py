"""``WS /player/stream``: a conexão do servidor do painel com o estado ao vivo (``api/live.py`` decide o que vai em cada uma).

A abertura passa pela mesma conferência da API: sub-rede, chave de serviço e limites. Nenhum navegador fala com esta rota.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

import tornado.websocket

from empiremuse.api.base import AUTH_KEY, ApiHandler
from empiremuse.api.errors import BOT_UNAVAILABLE, FORBIDDEN, ApiError, validation_failed
from empiremuse.api.live import CLOSE_TRY_AGAIN, LinkClosed, LiveLink
from empiremuse.api.session_kinds import PANEL_AND_ACTIVITY
from empiremuse.panel.sessions import sessions_available
from empiremuse.utils.user_ban import user_bans_of

logger = logging.getLogger(__name__)

SEND_TIMEOUT_S = 60.0  # um quadro que não sai nesse tempo é uma conexão morta


class PlayerStreamHandler(ApiHandler, tornado.websocket.WebSocketHandler):
    auth = AUTH_KEY
    session_kinds = PANEL_AND_ACTIVITY  # por assinatura: o token vem em cada ``subscribe``
    max_message_size = 1024
    link: Optional[LiveLink] = None
    _task: Optional[asyncio.Task[None]] = None

    def prepare(self) -> None:
        super().prepare()
        if self.request.method != "GET":
            return
        if not sessions_available(self.ctx.store, user_bans_of(self.ctx.pool)):
            raise ApiError(503, BOT_UNAVAILABLE)
        headers = self.request.headers
        if "Origin" in headers:  # só um navegador manda, e nenhum fala com esta rota
            raise ApiError(403, FORBIDDEN)
        if headers.get("Upgrade", "").lower() != "websocket" or headers.get("Sec-WebSocket-Version") != "13":
            raise validation_failed("upgrade")

    def open(self, *args: Any, **kwargs: Any) -> None:
        self.link = LiveLink(self.ctx, self.key_fingerprint, self._send)
        self.ctx.live_links.add(self.link)
        self._task = asyncio.get_running_loop().create_task(self._run(self.link))

    async def _run(self, link: LiveLink) -> None:
        code = CLOSE_TRY_AGAIN
        try:
            await link.run()
        except LinkClosed as closed:
            code = closed.code
        except Exception:  # noqa: BLE001 - o painel reconecta; o erro vai ao log
            logger.exception("Estado ao vivo: a conexão do painel falhou")
        self.close(code)

    async def _send(self, text: str) -> None:
        """Espera o quadro sair: é o que impede a fila de envio de crescer com um painel lento."""
        try:
            await asyncio.wait_for(self.write_message(text), SEND_TIMEOUT_S)
        except tornado.websocket.WebSocketClosedError, TimeoutError:
            raise LinkClosed from None

    def on_message(self, message: str | bytes) -> None:
        if self.link is not None:
            self.link.receive(message)

    def on_close(self) -> None:
        if self.link is not None:
            self.ctx.live_links.discard(self.link)
        if self._task is not None:
            self._task.cancel()
