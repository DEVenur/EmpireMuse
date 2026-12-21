"""Rotas de descobrir (contrato do player, I8): as mais tocadas no bot, a parada do Deezer e "para você". Só com ``PLAYER_DISCOVER``."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Any, TypeVar

from empiremuse.api.base import AUTH_SESSION, ApiHandler
from empiremuse.api.errors import BOT_UNAVAILABLE, SESSION_EXPIRED, ApiError
from empiremuse.api.session_kinds import PANEL_AND_ACTIVITY
from empiremuse.player.discover import Discover, DiscoverUnavailable

T = TypeVar("T")


class DiscoverHandler(ApiHandler):
    auth = AUTH_SESSION
    session_kinds = PANEL_AND_ACTIVITY
    own_limit = "discover"

    @property
    def user_id(self) -> int:
        return int(self.session.user.id)

    @property
    def discover(self) -> Discover:
        assert self.ctx.discover is not None  # sem ela as rotas não são registradas
        return self.ctx.discover

    async def ask(self, asked: Awaitable[T]) -> T:
        """O que veio, só se a sessão ainda vale: depois do apagamento de dados nenhum ``ref`` novo é guardado."""
        try:
            found = await asked
        except DiscoverUnavailable:
            self._still_here()
            raise ApiError(503, BOT_UNAVAILABLE) from None
        self._still_here()
        return found

    def _still_here(self) -> None:
        if not self.session_alive():
            raise ApiError(401, SESSION_EXPIRED)

    def rows(self, tracks: list[Any]) -> list[dict[str, Any]]:
        return self.discover.rows(self.user_id, tracks)


class DiscoverTopHandler(DiscoverHandler):
    async def get(self) -> None:
        self.write({"items": self.rows(await self.ask(self.discover.top(self.user_id)))})


class DiscoverChartHandler(DiscoverHandler):
    async def get(self) -> None:
        self.write({"provider": "deezer", "items": self.rows(await self.ask(self.discover.chart(self.user_id)))})


class DiscoverForYouHandler(DiscoverHandler):
    async def get(self) -> None:
        tracks = await self.ask(self.discover.for_you(self.user_id, self.session_alive))
        self.write({"provider": "last.fm", "linked": tracks is not None, "items": self.rows(tracks or [])})


def discover_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI)."""
    return [
        ("/discover/top", DiscoverTopHandler, "/discover/top"),
        ("/discover/chart", DiscoverChartHandler, "/discover/chart"),
        ("/discover/for-you", DiscoverForYouHandler, "/discover/for-you"),
    ]
