"""Rotas das contas ligadas do YouTube e do Spotify (contrato do player, I7), só na sessão do painel e só as da pessoa da sessão.

Ligar é um consentimento à parte do login: a rota ``authorize`` dá o endereço do Discord, o painel recebe a volta e a entrega em
``POST /account/connections``. O bot confere a volta (``state`` da própria sessão, ``iss`` do Discord, mesmo usuário), lê as contas uma vez e
revoga o token. Só existem com ``LINKED_ACCOUNTS`` ligada.
"""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import asdict
from typing import Any, NamedTuple, TypeVar

from empiremuse.api.context import ApiContext
from empiremuse.api.data import DataHandler
from empiremuse.api.discord_token import read_with_code
from empiremuse.api.errors import (
    BOT_UNAVAILABLE,
    REAUTH_USER_MISMATCH,
    SESSION_EXPIRED,
    ApiError,
    not_found,
    validation_failed,
)
from empiremuse.api.linked_accounts import CONSENT_TTL_S, LinkedAccounts
from empiremuse.panel.oauth import CONNECTIONS_SCOPE, ISSUER, PROMPT_CONSENT, DiscordOAuthClient, parse_user
from empiremuse.rules.user_connections import TYPES, Connection, from_discord
from empiremuse.utils.user_connections import ConnectionsUnavailable, ConnectionWriteDropped, Writer

CODE_MAX_LENGTH = 512
STATE_MAX_LENGTH = 128
ISS_MAX_LENGTH = 128
TYPE = f"({'|'.join(TYPES)})"

T = TypeVar("T")


class Answer(NamedTuple):
    """O que o Discord mandou na volta do consentimento, como o painel o recebeu."""

    code: str
    state: str
    iss: str


def parse_answer(body: dict[str, Any]) -> Answer:
    limits = {"code": CODE_MAX_LENGTH, "state": STATE_MAX_LENGTH, "iss": ISS_MAX_LENGTH}
    values = {name: body.get(name) for name in limits}
    bad = [
        name
        for name, value in values.items()
        if not isinstance(value, str) or not 0 < len(value) <= limits[name] or not value.isascii()
    ]
    if bad:
        raise validation_failed(*bad)
    return Answer(**values)  # type: ignore[arg-type]


class ConnectionsHandler(DataHandler):
    def initialize(self, ctx: ApiContext) -> None:
        super().initialize(ctx)
        self.own_limit = "connections_read" if self.request.method == "GET" else "connections_write"

    @property
    def user_id(self) -> int:
        return int(self.session.user.id)

    @property
    def linked(self) -> LinkedAccounts:
        assert self.ctx.linked_accounts is not None  # sem elas as rotas não são registradas
        return self.ctx.linked_accounts

    def writer(self) -> Writer:
        return self.linked.store.writer(self.user_id, self.session_alive)

    async def ask(self, asked: Awaitable[T]) -> T:
        """O que o banco respondeu, só se a sessão ainda vale."""
        try:
            answer = await asked
        except ConnectionWriteDropped:
            raise ApiError(401, SESSION_EXPIRED) from None
        except ConnectionsUnavailable:
            raise ApiError(503, BOT_UNAVAILABLE) from None
        self.still_here()
        return answer

    def still_here(self) -> None:
        if not self.session_alive():
            raise ApiError(401, SESSION_EXPIRED)

    def oauth(self) -> DiscordOAuthClient:
        if (client := self.ctx.oauth_provider()) is None:
            raise ApiError(503, BOT_UNAVAILABLE)
        return client

    def show(self, connections: tuple[Connection, ...]) -> None:
        self.write(
            {
                "connections": [
                    {
                        "type": connection.type,
                        "name": connection.name,
                        "linked_at": self.ctx.iso_at(connection.linked_at / 1000),
                        "last_used_day": connection.last_used_day,
                    }
                    for connection in connections
                ]
            }
        )


class ConnectionListHandler(ConnectionsHandler):
    """``GET``: as contas ligadas. ``POST``: a volta do consentimento, que troca a lista inteira."""

    async def get(self) -> None:
        self.show(await self.ask(self.linked.store.all(self.user_id)))

    async def post(self) -> None:
        writer, answer = self.writer(), parse_answer(self.json_body())
        oauth = self.oauth()
        verifier = self.linked.consents.finish(self.session_token or "", answer.state)
        if verifier is None:
            raise validation_failed("state")  # de outra sessão, já usado ou vencido: não se distingue
        if answer.iss != ISSUER:
            raise validation_failed("iss")

        async def read(access_token: str) -> list[Any]:
            if parse_user(await oauth.fetch_user(access_token)).id != self.session.user.id:
                raise ApiError(403, REAUTH_USER_MISMATCH)  # antes de ler as contas de outra pessoa
            return await oauth.fetch_connections(access_token)

        with self.linked.store.linking(self.user_id) as unlinked:
            raw = await read_with_code(
                oauth, answer.code, verifier, read, redirect_uri=self.ctx.settings.connections_redirect_uri
            )
            found = from_discord(raw, self.linked.store.now())
            try:
                saved = await self.ask(self.linked.store.replace(writer, found, unlinked))
            finally:  # a gravação vale mesmo que a sessão acabe nela, e a listagem guardada pode ser da conta de antes
                self.linked.lists.forget_user(self.user_id)
        self.show(saved)


class ConnectionConsentHandler(ConnectionsHandler):
    """``POST /account/connections/authorize``: o endereço do Discord para onde o painel manda o navegador."""

    async def post(self) -> None:
        oauth = self.oauth()
        state, challenge = self.linked.consents.start(self.session_token or "", self.user_id)
        url = oauth.authorize_url(
            state,
            challenge,
            PROMPT_CONSENT,  # a tela do Discord aparece sempre: a pessoa vê com qual conta está e o que autoriza
            scope=CONNECTIONS_SCOPE,
            redirect_uri=self.ctx.settings.connections_redirect_uri,
        )
        self.write({"url": url, "expires_in": CONSENT_TTL_S})


class ConnectionHandler(ConnectionsHandler):
    async def delete(self, type_: str) -> None:
        """Desliga a conta. A que não está ligada dá o mesmo ``204``."""
        try:
            await self.ask(self.linked.store.disconnect(self.writer(), type_))
        finally:  # como em ``POST``
            self.linked.lists.forget(self.user_id, type_)
        self.set_status(204)


class ConnectionPlaylistsHandler(ConnectionsHandler):
    """``GET /account/connections/{type}/playlists``: as playlists públicas da conta. Conta como uso."""

    def initialize(self, ctx: ApiContext) -> None:
        super().initialize(ctx)
        self.own_limit = "connections_playlists"

    async def get(self, type_: str) -> None:
        connection = await self.ask(self.linked.store.use(self.writer(), type_))
        # sem espera até aqui: um desligamento que venha agora ainda acha esta leitura para cancelar (``UserConnections.use``)
        listing = None if connection is None else await self.linked.lists.read(self.user_id, connection)
        self.still_here()
        if listing is None:
            raise not_found()
        self.write({"status": listing.status, "playlists": [playlist._asdict() for playlist in listing.playlists]})


class ConnectionExportHandler(ConnectionsHandler):
    """``GET /account/connections/export``: tudo o que está guardado, com o id das contas."""

    def initialize(self, ctx: ApiContext) -> None:
        super().initialize(ctx)
        self.own_limit = "connections_export"

    async def get(self) -> None:
        found = await self.ask(self.linked.store.all(self.user_id))
        self.write(
            {
                "connections": [
                    {**asdict(connection), "linked_at": self.ctx.iso_at(connection.linked_at / 1000)}
                    for connection in found
                ]
            }
        )


def connection_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI)."""
    base = "/account/connections"
    return [
        (base, ConnectionListHandler, base),
        (f"{base}/authorize", ConnectionConsentHandler, f"{base}/authorize"),
        (f"{base}/export", ConnectionExportHandler, f"{base}/export"),
        (f"{base}/{TYPE}", ConnectionHandler, base + "/{type}"),
        (f"{base}/{TYPE}/playlists", ConnectionPlaylistsHandler, base + "/{type}/playlists"),
    ]
