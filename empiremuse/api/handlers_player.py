"""Rotas do player (contrato do player, I2). A pessoa é a da sessão e a call é a em que os gateways a veem: nenhum id vem do cliente."""

from __future__ import annotations

import re
from typing import Any

from empiremuse.api.base import AUTH_SESSION, ApiHandler
from empiremuse.api.errors import BOT_UNAVAILABLE, SESSION_EXPIRED, ApiError, validation_failed
from empiremuse.api.live import detached_reason, read_guild_data
from empiremuse.api.session_kinds import PANEL_AND_ACTIVITY
from empiremuse.api.stream import PlayerStreamHandler
from empiremuse.player.call import look, others_in_queue, resolve_call
from empiremuse.player.snapshot import clock_section, common_sections, me_section, queue_section, read_scene

_OFFSET = re.compile(r"[0-9]{1,5}", re.ASCII)


class PlayerHandler(ApiHandler):
    """``GET /player``: o player da call da pessoa agora; ``offset`` pede outra página da fila."""

    auth = AUTH_SESSION
    session_kinds = PANEL_AND_ACTIVITY
    own_limit = "player_read"

    async def get(self) -> None:
        offsets = self.get_query_arguments("offset", strip=False) or ["0"]
        if len(offsets) != 1 or not _OFFSET.fullmatch(offsets[0]):
            raise validation_failed("offset")
        session, pool = self.session, self.ctx.pool
        user_id = int(session.user.id)
        call = resolve_call(pool, user_id, session.place.guild_id if session.place is not None else None)
        if isinstance(call, str):
            self._detached(detached_reason(call))
            return
        try:
            guild_data = await read_guild_data(call)
        except TimeoutError:
            raise ApiError(503, BOT_UNAVAILABLE) from None  # banco lento: o painel tenta de novo
        # daqui até a resposta não há ``await``: a sessão e a call conferidas agora valem para o que sai
        if not self.session_alive():
            raise ApiError(401, SESSION_EXPIRED)
        scene, place = read_scene(call, guild_data), look(call, user_id)
        if scene is None or isinstance(place, str):
            self._detached(detached_reason(place if isinstance(place, str) else "bot_unavailable", call, user_id))
            return
        now_ms = int(self.ctx.wall_clock() * 1000)
        self.write(
            {
                "epoch": str(call.player.queue.epoch),
                "seq": 0,
                "server_ms": now_ms,
                **common_sections(pool, scene),
                "clock": clock_section(call.player, now_ms),
                "queue": queue_section(scene, int(offsets[0])),
                "me": me_section(scene, place.member, others_in_queue=others_in_queue(call.player, user_id)),
            }
        )

    def _detached(self, reason: str) -> None:
        self.write({"state": "detached", "reason": reason})


def player_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI)."""
    return [
        ("/player", PlayerHandler, "/player"),
        ("/player/stream", PlayerStreamHandler, "/player/stream"),
    ]
