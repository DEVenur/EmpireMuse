"""Rotas da home (contrato do player, I8 e I8b): as mais tocadas no bot, a parada do Brasil, "Parecidas", os mixes e o que a call ouviu há pouco.
Só com ``PLAYER_DISCOVER``."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Any, TypeVar

from empiremuse.api.base import AUTH_SESSION, ApiHandler
from empiremuse.api.errors import BOT_UNAVAILABLE, NOT_FOUND, SESSION_EXPIRED, ApiError
from empiremuse.api.session_kinds import PANEL_AND_ACTIVITY
from empiremuse.player.call import resolve_call
from empiremuse.player.discover import Discover, DiscoverUnavailable, recent_songs
from empiremuse.player.mixes import Mix, Mixes
from empiremuse.player.snapshot import track_fields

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


class DiscoverTopHandler(DiscoverHandler):
    async def get(self) -> None:
        self.write({"items": self.discover.rows(self.user_id, await self.ask(self.discover.top(self.user_id)))})


class DiscoverChartHandler(DiscoverHandler):
    async def get(self) -> None:
        songs = await self.ask(self.discover.chart())
        self.write({"provider": "deezer", "items": self.discover.song_rows(self.user_id, songs)})


class DiscoverSimilarHandler(DiscoverHandler):
    async def get(self) -> None:
        assert self.ctx.similar is not None  # nasce com ``discover``
        place = self.session.place
        found = await self.ask(self.ctx.similar.read(self.user_id, None if place is None else place.guild_id))
        track, songs = found.track, found.songs
        seed = None if track is None else {"track_id": track.unique_id, "title": track_fields(track)["title"]}
        self.write({"provider": found.provider, "seed": seed, "items": self.discover.song_rows(self.user_id, songs)})


class RecentHandler(DiscoverHandler):
    """``GET /player/recent``: o que o player da call da pessoa tocou há pouco. Como em ``GET /player``, só quem está na call vê; são só as
    músicas, sem dizer quem pediu."""

    def get(self) -> None:
        place = self.session.place
        call = resolve_call(self.ctx.pool, self.user_id, None if place is None else place.guild_id)
        songs = [] if isinstance(call, str) else recent_songs(call.player.played)
        self.write({"items": self.discover.rows(self.user_id, songs)})


class MixesHandler(DiscoverHandler):
    @property
    def mixes(self) -> Mixes:
        assert self.ctx.mixes is not None  # nasce com ``discover``
        return self.ctx.mixes

    def get(self) -> None:
        day, mixes = self.mixes.today()
        self.write({"day": day, "items": [self._card(mix) for mix in mixes.values()]})

    def _card(self, mix: Mix) -> dict[str, Any]:
        covers = self.discover.song_rows(self.user_id, mix.covers)
        return {
            "id": mix.id,
            "count": len(mix.songs),
            "duration_ms": mix.duration_ms,
            "cover_refs": [row["ref"] for row in covers],
        }


class MixHandler(MixesHandler):
    def get(self, genre_id: str) -> None:
        day, mixes = self.mixes.today()
        if (mix := mixes.get(genre_id)) is None:
            raise ApiError(404, NOT_FOUND)
        self.write({"id": mix.id, "day": day, "items": self.discover.song_rows(self.user_id, mix.songs)})


def discover_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI)."""
    return [
        ("/discover/top", DiscoverTopHandler, "/discover/top"),
        ("/discover/chart", DiscoverChartHandler, "/discover/chart"),
        ("/discover/similar", DiscoverSimilarHandler, "/discover/similar"),
        ("/player/recent", RecentHandler, "/player/recent"),
        ("/discover/mixes", MixesHandler, "/discover/mixes"),
        (r"/discover/mixes/([a-z][a-z0-9_]{1,23})", MixHandler, "/discover/mixes/{id}"),
    ]
