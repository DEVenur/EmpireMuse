"""Rotas das playlists de cada pessoa (contrato do player, I6). O dono é sempre o da sessão: a playlist de outra pessoa é o mesmo ``404``
de uma que não existe. Só existem com ``USER_PLAYLISTS`` ligada.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from itertools import islice
from typing import Any, TypeVar

from empiremuse.api.context import ApiContext
from empiremuse.api.errors import (
    BOT_UNAVAILABLE,
    SESSION_EXPIRED,
    ApiError,
    conflict,
    not_found,
    validation_failed,
)
from empiremuse.api.handlers_player import PlayerWriteHandler
from empiremuse.api.idempotency import Reply
from empiremuse.api.player_results import refusal
from empiremuse.api.session_kinds import PANEL_ONLY
from empiremuse.api.writes_player import Placement, parse_play, parse_resolve
from empiremuse.api.writes_playlists import AddRef, Asked, parse_change, parse_name, parse_rev
from empiremuse.player.results import Done, Refused, Result
from empiremuse.player.saved import item_fields, item_of, saved_cover, track_of
from empiremuse.rules.user_playlists import Add, Item, ItemMissing, Op, Playlist, PlaylistFull, apply_ops, fit_name
from empiremuse.utils.user_playlists import (
    PlaylistConflict,
    PlaylistNotFound,
    PlaylistsUnavailable,
    PlaylistWriteDropped,
    TooManyPlaylists,
    UserPlaylists,
    Writer,
)

IMPORTED_NAME = "Playlist importada"
PLAYLIST_ID = "([0-9a-f]{16})"

T = TypeVar("T")

STORE_ERRORS = (
    PlaylistNotFound,
    PlaylistConflict,
    PlaylistWriteDropped,
    PlaylistsUnavailable,
    TooManyPlaylists,
    PlaylistFull,
    ItemMissing,
)


def _failure(error: Exception) -> ApiError:
    """A falha do store como a resposta da API."""
    if isinstance(error, PlaylistNotFound):
        return not_found()
    if isinstance(error, PlaylistConflict):
        return conflict(str(error.current))
    if isinstance(error, PlaylistWriteDropped):
        return ApiError(401, SESSION_EXPIRED)
    if isinstance(error, (TooManyPlaylists, PlaylistFull)):
        return validation_failed("limit")
    if isinstance(error, ItemMissing):
        return validation_failed("item_id")
    return ApiError(503, BOT_UNAVAILABLE)


class PlaylistsHandler(PlayerWriteHandler):
    """Base: os baldes por pessoa, o store e o que sai de uma playlist."""

    def initialize(self, ctx: ApiContext) -> None:
        super().initialize(ctx)
        self.own_limit = "playlists_read" if self.request.method == "GET" else "playlists_write"

    @property
    def user_id(self) -> int:
        return int(self.session.user.id)

    @property
    def playlists(self) -> UserPlaylists:
        assert self.ctx.playlists is not None  # sem elas as rotas não são registradas
        return self.ctx.playlists

    def writer(self) -> Writer:
        return self.playlists.writer(self.user_id, self.session_alive)

    async def run_new(self, body: Any, add: Callable[[Writer], Awaitable[Reply]]) -> None:
        """Um pedido que cria uma playlist, sem versão que impeça a segunda: o que parou, ou falhou, depois de poder ter gravado não é feito
        de novo pela mesma ``Idempotency-Key``."""
        touched: list[bool] = []
        writer = self.writer()._replace(on_write=lambda: touched.append(True))
        await self.run_write(body, lambda: add(writer), wrote=lambda: bool(touched), refusal_undoes=False)

    async def ask(self, asked: Awaitable[T]) -> T:
        """O que o store respondeu, só se a sessão ainda vale."""
        try:
            answer = await asked
        except STORE_ERRORS as error:
            raise _failure(error) from None
        self.still_here()
        return answer

    def still_here(self) -> None:
        if not self.session_alive():
            raise ApiError(401, SESSION_EXPIRED)

    def summary(self, playlist: Playlist) -> dict[str, Any]:
        cover = next((item.item_id for item in playlist.items if saved_cover(item) is not None), None)
        return {
            **self._head(playlist),
            "count": len(playlist.items),
            "duration_ms": sum(item.duration_ms or 0 for item in playlist.items),
            "cover_item": cover,
        }

    def detail(self, playlist: Playlist) -> dict[str, Any]:
        return {**self._head(playlist), "items": [item_fields(item) for item in playlist.items]}

    def _head(self, playlist: Playlist) -> dict[str, Any]:
        return {
            "id": playlist.id,
            "name": playlist.name,
            "rev": playlist.rev,
            "created_at": self.ctx.iso_at(playlist.created_at / 1000),
            "updated_at": self.ctx.iso_at(playlist.updated_at / 1000),
        }


class PlaylistListHandler(PlaylistsHandler):
    """``GET /playlists``: as da pessoa, sem as músicas. ``POST /playlists``: uma nova, vazia."""

    async def get(self) -> None:
        found = await self.ask(self.playlists.summaries(self.user_id))
        self.write({"playlists": [self.summary(playlist) for playlist in found], "limits": self._limits()})

    def _limits(self) -> dict[str, int]:
        return {"playlists": self.playlists.limits.playlists, "items": self.playlists.limits.items}

    async def post(self) -> None:
        body = self.json_body()
        name = parse_name(body)

        async def add(writer: Writer) -> Reply:
            return Reply(201, self.summary(await self.ask(self.playlists.create(writer, name))))

        await self.run_new(body, add)


class PlaylistHandler(PlaylistsHandler):
    """``/playlists/{id}``: lê, muda (até 50 mudanças, todas ou nenhuma) e apaga. O ``rev`` já impede a mudança repetida."""

    async def get(self, playlist_id: str) -> None:
        self.write(self.detail(await self.ask(self.playlists.get(self.user_id, playlist_id))))

    async def patch(self, playlist_id: str) -> None:
        rev, asked = parse_change(self.json_body())
        writer, ops = self.writer(), self._ops(asked)
        limit = self.playlists.limits.items
        changed = self.playlists.change(writer, playlist_id, rev, lambda playlist: apply_ops(playlist, ops, limit))
        self.write(self.detail(await self.ask(changed)))

    async def delete(self, playlist_id: str) -> None:
        rev = parse_rev(self.json_body())
        await self.ask(self.playlists.delete(self.writer(), playlist_id, rev))
        self.set_status(204)

    def _ops(self, asked: list[Asked]) -> list[Op]:
        return [Add(self._found(op.ref)) if isinstance(op, AddRef) else op for op in asked]

    def _found(self, ref: str) -> Item:
        track = self.ctx.player_refs.get(self.user_id, ref)
        if track is None:  # vencido ou de outra pessoa; ``404`` aqui diria que a playlist não existe
            raise validation_failed("ref")
        item = item_of(track)
        if item is None:
            raise refusal(Refused("url_refused"))
        return item


class PlaylistCopyHandler(PlaylistsHandler):
    """``POST /playlists/{id}/copy``: outra igual, da mesma pessoa."""

    async def post(self, playlist_id: str) -> None:
        async def add(writer: Writer) -> Reply:
            return Reply(201, self.summary(await self.ask(self.playlists.copy(writer, playlist_id))))

        await self.run_new({}, add)


class PlaylistImportHandler(PlaylistsHandler):
    """``POST /playlists/import``: guarda a lista de um link, pelas mesmas regras de ``/player/resolve``."""

    async def post(self) -> None:
        body = self.json_body()
        url = parse_resolve(body)
        self._spend(self.ctx.limits.player_resolve, self.session.user.id)

        async def add(writer: Writer) -> Reply:
            await self.ask(self.playlists.check_room(self.user_id))
            found = await self.ctx.player_search.open_list(self.actor(), url)
            self.still_here()  # o apagamento cancela a busca: a resposta é a da sessão que acabou
            if isinstance(found, Refused):
                raise refusal(found)
            valid = (item for item in map(item_of, found.tracks) if item is not None)
            items = list(islice(valid, self.playlists.limits.items))
            if not items:
                raise refusal(Refused("no_results"))
            name = fit_name(found.name, IMPORTED_NAME)
            new = await self.ask(self.playlists.create(writer, name, items))
            return Reply(
                201,
                {"playlist": self.summary(new), "added": len(items), "skipped": len(found.tracks) - len(items)},
            )

        await self.run_new(body, add)


class PlaylistPlayHandler(PlaylistsHandler):
    """``POST /playlists/{id}/play``: põe a playlist na fila da call, pela porta única. Cada link guardado passa de novo pelas regras de um
    link digitado: o que não passa não entra."""

    async def post(self, playlist_id: str) -> None:
        body = self.json_body()
        placement = parse_play(body)
        self.require_idempotency_key()
        self._spend(self.ctx.limits.player_queue, self.session.user.id)

        await self.run_enqueue(body, lambda on_write: self._play(playlist_id, placement, on_write))

    async def _play(self, playlist_id: str, placement: Placement, on_write: Callable[[bool], None]) -> Result:
        saved = (await self.ask(self.playlists.get(self.user_id, playlist_id))).items
        if not saved:
            return Refused("no_results")
        tracks = [track for track in (track_of(item, self.user_id) for item in saved) if track is not None]
        # a call e as regras do pedido primeiro: quem não pode tocar não gasta a conferência dos links, que é uma só para o bot inteiro
        if refused := await self.ctx.pool.player_control.may_enqueue(self.actor(), tracks, **asdict(placement)):
            return refused
        self.still_here()
        unsafe = await self.ctx.player_search.unsafe_links(self.user_id, (track.uri for track in tracks))
        self.still_here()
        if isinstance(unsafe, Refused):
            return unsafe
        safe = [track for track in tracks if track.uri not in unsafe]
        if not safe:
            return Refused("url_refused")
        result = await self.put_in_queue(self.actor(), safe, placement, on_write)
        if isinstance(result, Done):
            skipped = result.fields["skipped"] + len(saved) - len(safe)
            return replace(result, fields={**result.fields, "skipped": skipped})
        return result


class PlaylistExportHandler(PlaylistsHandler):
    """``GET /playlists/export``: tudo o que está guardado, só na sessão do painel."""

    session_kinds = PANEL_ONLY

    def initialize(self, ctx: ApiContext) -> None:
        super().initialize(ctx)
        self.own_limit = "playlists_export"  # a resposta inteira fica na memória: não vai com as leituras

    async def get(self) -> None:
        found = await self.ask(self.playlists.all(self.user_id))
        playlists = [{**self._head(playlist), "items": [asdict(item) for item in playlist.items]} for playlist in found]
        self.set_header("Content-Type", "application/json; charset=UTF-8")
        self.write(json.dumps({"playlists": playlists}, ensure_ascii=False))


def playlist_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI)."""
    one = f"/playlists/{PLAYLIST_ID}"
    return [
        ("/playlists", PlaylistListHandler, "/playlists"),
        ("/playlists/import", PlaylistImportHandler, "/playlists/import"),
        ("/playlists/export", PlaylistExportHandler, "/playlists/export"),
        (one, PlaylistHandler, "/playlists/{playlist_id}"),
        (f"{one}/copy", PlaylistCopyHandler, "/playlists/{playlist_id}/copy"),
        (f"{one}/play", PlaylistPlayHandler, "/playlists/{playlist_id}/play"),
    ]
