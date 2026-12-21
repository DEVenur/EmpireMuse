"""Servidor da API em teste: ``AsyncHTTPTestCase`` com relógios falsos, OAuth falso e pool de dublê (nada de rede real)."""

import asyncio
import json
from types import SimpleNamespace

from tornado.testing import AsyncHTTPTestCase

from empiremuse.api.activity_instances import ActivityInstances
from empiremuse.api.context import ApiContext
from empiremuse.api.idempotency import IdempotencyStore
from empiremuse.api.keys import ServiceKeys, key_fingerprint
from empiremuse.api.limits import ApiLimits
from empiremuse.api.live import LiveLinks
from empiremuse.api.linked_accounts import Consents, LinkedAccounts
from empiremuse.api.runtime import register_user_listeners
from empiremuse.api.server import API_PREFIX, ApiHTTPServer, build_api_app
from empiremuse.api.settings import load_external_panel_settings
from empiremuse.api.signing import PURPOSE_ERASURE, PURPOSE_JUKEBOX, PURPOSE_RADIO_RESET, derive_key
from empiremuse.panel.authz import GuildAuthorizer
from empiremuse.panel.member_authz import MemberAuthorizer
from empiremuse.panel.oauth import DiscordOAuthClient, DiscordOAuthError
from empiremuse.panel.services.jukebox import JukeboxService
from empiremuse.panel.services.radio import RadioPage
from empiremuse.panel.services.radio_setup import RadioSetupService
from empiremuse.panel.services.radio_stations import StationsPage
from empiremuse.panel.services.tokens import SignedTokens
from empiremuse.panel.sessions import ActivityPlace, ActivitySessionStore, PanelUser
from empiremuse.panel.settings import load_session_limits
from empiremuse.panel.state import ensure_panel_state
from empiremuse.player.linked_lists import LinkedLists
from empiremuse.player.discover import Discover
from empiremuse.player.mixes import Mixes
from empiremuse.player.similar import SimilarList
from empiremuse.player.refs import RefStore
from empiremuse.player.search import PlayerSearch
from empiremuse.rules.cover import parse_cover_hosts
from empiremuse.rules.user_playlists import Limits
from empiremuse.utils.music.player_covers import PlayerCovers
from empiremuse.utils.user_connections import UserConnections
from empiremuse.utils.track_counts import TrackCounts
from empiremuse.utils.user_playlists import UserPlaylists
from tests.api.helpers import NOW, SERVICE_KEY, WEB_PORT, external_config

CLIENT_ID = "123456789012345678"
CODE = "codigo-do-discord-segredo-1"
VERIFIER = "v" * 50
ACCESS_TOKEN = "token-do-discord-segredo-9"
USER = {"id": "1001", "username": "alice", "global_name": "Alice", "avatar": "av1"}
GUILDS = [
    {"id": "1", "name": "Dono", "icon": None, "owner": True, "permissions": "0"},
    {"id": "2", "name": "Admin", "icon": "ic", "owner": False, "permissions": str(0x8)},
    {"id": "3", "name": "Membro", "icon": None, "owner": False, "permissions": "0"},  # sem gerência: filtrado
]


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeOAuth(DiscordOAuthClient):
    """Cliente OAuth sem rede: `identities` mapeia o ``code`` ao usuário; `fail_at` ∈ {exchange, user, guilds, revoke}."""

    def __init__(self, settings):
        super().__init__(settings, CLIENT_ID)
        self.calls: list[str] = []
        self.identities: dict[str, dict] = {CODE: USER}
        self.fail_at: str | None = None
        self.fail_status: int | None = None
        self.issued: dict[str, dict] = {}
        self.guilds: list[dict] = GUILDS  # os servidores que o Discord devolve (um teste pode trocar)
        self.before_exchange = (
            None  # chamado (sem await) durante a troca, para simular o que acontece enquanto o Discord responde
        )
        self.hold_until = 0  # segura a troca até chegarem tantas requisições (prova a concorrência de verdade)
        self._arrived = 0
        self._gate: asyncio.Event | None = None

    async def exchange_code(self, code, code_verifier, *, redirect_uri=None):
        self.calls.append("exchange")
        if self.hold_until:
            self._gate = self._gate or asyncio.Event()
            self._arrived += 1
            if self._arrived >= self.hold_until:
                self._gate.set()
            await self._gate.wait()
        if self.before_exchange is not None:
            self.before_exchange()
        if code_verifier != VERIFIER:  # o verifier tem de chegar ao Discord igual ao do corpo
            raise DiscordOAuthError("verifier errado", 400)
        if self.fail_at == "exchange" or code not in self.identities:
            raise DiscordOAuthError("recusado", self.fail_status if self.fail_at == "exchange" else 400)
        token = f"{ACCESS_TOKEN}-{len(self.issued)}"
        self.issued[token] = self.identities.pop(code)  # o código é de uso único
        return token

    async def exchange_activity_code(self, code):
        return await self.exchange_code(code, VERIFIER)

    async def fetch_user(self, access_token):
        self.calls.append("user")
        if self.fail_at == "user":
            raise DiscordOAuthError("falha", 500)
        return dict(self.issued[access_token])

    async def fetch_guilds(self, access_token):
        self.calls.append("guilds")
        if self.fail_at == "guilds":
            raise DiscordOAuthError("falha", 500)
        return list(self.guilds)

    async def revoke(self, access_token):
        self.calls.append("revoke")
        if self.fail_at == "revoke":
            raise DiscordOAuthError("falha", 500)


class ApiTestCase(AsyncHTTPTestCase):
    """Base: ``self.api(...)`` manda a chave de serviço (e o token de sessão quando dado)."""

    config_overrides: dict = {}
    networks: tuple = ()
    cover_wait_s = 5.0

    async def short_link(self, url):
        raise AssertionError("nenhum teste abre um atalho de verdade")

    async def cover_body(self, url):
        raise AssertionError("nenhum teste busca uma capa de verdade")

    async def cover_images(self, fmt, data):
        raise AssertionError("nenhum teste abre o processo das capas pela API")

    async def guard_url(self, url, **_):
        """No lugar do filtro que resolve o DNS."""

    def get_app(self):
        self.clock = FakeClock()
        self.wall = FakeClock(NOW)
        self.pool = self.make_pool()
        config = external_config(**self.config_overrides)
        self.settings = load_external_panel_settings(config, web_port=WEB_PORT, now=NOW)
        state = ensure_panel_state(self.pool, load_session_limits(config), clock=self.clock, session_clock=self.wall)
        self.store = state.session_store
        self.oauth = FakeOAuth(self.settings)
        refs = RefStore(self.clock)
        search = PlayerSearch(self.pool, refs, location=self.short_link, guard=self.guard_url)
        self.counts = TrackCounts(self.pool, enabled=True, clock=self.clock, wall_clock=self.wall)
        activity_store, live_links = ActivitySessionStore(self.store.now), LiveLinks()
        self.ctx = ApiContext(
            settings=self.settings,
            keys=ServiceKeys(self.settings.service_key, self.settings.previous_key, self.settings.previous_expires_at),
            store=self.store,
            activity_store=activity_store,
            limits=ApiLimits(self.clock),
            oauth_provider=lambda: self.oauth,
            pool=self.pool,
            clock=self.clock,
            wall_clock=self.wall,
            bot_version=lambda: "9.9.9",
            authorizer=GuildAuthorizer(self.pool, clock=self.clock),
            settings_service=state.settings_service,
            account_service=state.account_service,
            idempotency=IdempotencyStore(self.clock),
            erase_tokens=SignedTokens(derive_key(self.settings.signing_secret, PURPOSE_ERASURE), self.clock),
            radio_page=RadioPage(),
            stations_page=StationsPage(),
            jukebox_service=JukeboxService(
                state.task_runner,
                state.settings_service,
                derive_key(self.settings.signing_secret, PURPOSE_JUKEBOX),
                self.clock,
            ),
            radio_setup_service=RadioSetupService(
                derive_key(self.settings.signing_secret, PURPOSE_RADIO_RESET), self.clock
            ),
            member_authorizer=MemberAuthorizer(self.pool, clock=self.clock),
            player_refs=refs,
            player_search=search,
            player_covers=PlayerCovers(
                parse_cover_hosts("i.ytimg.com"),
                fetch=lambda url: self.cover_body(url),
                convert=lambda fmt, data: self.cover_images(fmt, data),
                clock=self.clock,
                ready=lambda: True,
                wait_s=self.cover_wait_s,
            ),
            playlists=self.make_playlists(),
            linked_accounts=self.make_linked_accounts(),
            discover=Discover(self.pool, self.counts, refs, search.unsafe_links, clock=self.clock),
            similar=SimilarList(self.pool),
            mixes=Mixes(self.pool, wall_clock=self.wall),
            activity=self.make_activity(activity_store, live_links),
            live_links=live_links,
        )
        register_user_listeners(self.store, self.ctx)  # a mesma ligação do runtime
        return build_api_app(self.ctx)

    def make_playlists(self):
        """As playlists de cada pessoa, ligadas aqui; no padrão da configuração são ``None`` e as rotas não existem."""
        return UserPlaylists(self.pool, Limits(), wall_clock=self.wall)

    def make_activity(self, store, live_links):
        """A Activity, ligada aqui; a tarefa de fundo dela não roda."""
        return ActivityInstances(self.pool, store, self.clock, on_end=live_links.poke)

    def make_linked_accounts(self):
        """As contas ligadas, ligadas aqui como as playlists."""
        lists = LinkedLists(self.channel_page, lambda: self.spotify_reader, clock=self.clock)
        return LinkedAccounts(UserConnections(self.pool, wall_clock=self.wall), lists, Consents(self.clock))

    spotify_reader = SimpleNamespace(forget=lambda profile_id: None)

    def channel_page(self, url):
        raise AssertionError("nenhum teste abre um canal de verdade")

    def make_pool(self):
        bot = SimpleNamespace(application_id=CLIENT_ID, is_ready=lambda: False, get_guild=lambda guild_id: None)
        return SimpleNamespace(bots=[bot], database=None, similar_songs=SimpleNamespace(configured=False))

    def advance(self, seconds: float) -> None:
        """Avança o relógio monótono do store e o de parede (as datas da resposta seguem os dois)."""
        self.clock.advance(seconds)
        self.wall.advance(seconds)

    def get_http_server(self):
        return ApiHTTPServer(self._app, self.networks, clock=self.clock)

    def api(self, method, path, *, key=SERVICE_KEY, session=None, body=None, headers=None, raw_body=None):
        hdrs = {"Accept": "application/json"}
        if key is not None:
            hdrs["Authorization"] = f"Bearer {key}"
        if session is not None:
            hdrs["X-EM-Session"] = session
        payload = raw_body
        if body is not None:
            payload = json.dumps(body)
            hdrs["Content-Type"] = "application/json"
        if payload is None and method in ("POST", "PUT", "PATCH"):
            payload = ""
        hdrs.update(headers or {})
        extra = {"allow_nonstandard_methods": True} if method == "DELETE" else {}  # o cliente recusa o corpo no DELETE
        return self.fetch(API_PREFIX + path, method=method, headers=hdrs, body=payload, raise_error=False, **extra)

    def login(self, code=CODE, *, key=SERVICE_KEY, **extra):
        response = self.api("POST", "/sessions", key=key, body={"code": code, "code_verifier": VERIFIER, **extra})
        return response

    def new_session(self, user_id="1001", key=SERVICE_KEY):
        code = f"codigo-{user_id}-{len(self.oauth.issued)}"
        self.oauth.identities[code] = {**USER, "id": user_id, "username": f"u{user_id}"}
        response = self.login(code, key=key)
        assert response.code == 201, response.body
        return json.loads(response.body)["session_token"]

    def new_activity_session(self, user_id="1001", *, guild_id=1, key=SERVICE_KEY):
        """O token de uma sessão da Activity direto na loja; ``tests/api/test_activity.py`` a abre pela rota."""
        user = PanelUser(user_id, f"u{user_id}", None, None)
        return self.ctx.activity_store.create(user, ActivityPlace(guild_id, "i-1"), key_fingerprint(key))


def body_of(response) -> dict:
    return json.loads(response.body)


def error_code(response) -> str:
    return body_of(response)["error"]["code"]
