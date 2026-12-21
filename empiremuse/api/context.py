"""O que os handlers da API compartilham: configuração, chaves, sessões, limites e relógios (todos injetáveis)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Callable, Optional

from empiremuse.api.activity_instances import ActivityInstances
from empiremuse.api.idempotency import IdempotencyStore
from empiremuse.api.keys import ServiceKeys
from empiremuse.api.limits import ApiLimits
from empiremuse.api.linked_accounts import LinkedAccounts
from empiremuse.api.live import LiveLinks
from empiremuse.api.settings import ExternalPanelSettings
from empiremuse.panel.authz import GuildAuthorizer
from empiremuse.panel.member_authz import MemberAuthorizer
from empiremuse.panel.oauth import DiscordOAuthClient
from empiremuse.panel.services.account import AccountService
from empiremuse.panel.services.jukebox import JukeboxService
from empiremuse.panel.services.radio import RadioPage
from empiremuse.panel.services.radio_setup import RadioSetupService
from empiremuse.panel.services.radio_stations import StationsPage
from empiremuse.panel.services.service import SettingsService
from empiremuse.panel.services.tokens import SignedTokens
from empiremuse.panel.sessions import ActivitySessionStore, SessionStore
from empiremuse.player.discover import Discover
from empiremuse.player.mixes import Mixes
from empiremuse.player.refs import RefStore
from empiremuse.player.search import PlayerSearch
from empiremuse.player.similar import SimilarList
from empiremuse.utils.music.player_covers import PlayerCovers
from empiremuse.utils.user_playlists import UserPlaylists


@dataclass(frozen=True)
class ApiContext:
    settings: ExternalPanelSettings
    keys: ServiceKeys
    store: SessionStore
    activity_store: (
        ActivitySessionStore  # as sessões da Activity (PT-01); nunca lida por uma rota que não declara o tipo
    )
    limits: ApiLimits
    oauth_provider: Callable[[], Optional[DiscordOAuthClient]]
    pool: Any
    clock: Callable[[], float]  # monótono: limites, idempotência, tokens assinados e caches (nunca a sessão)
    wall_clock: Callable[[], float]  # epoch, para a chave anterior; as datas de sessão vêm de ``store.now()`` (C3)
    bot_version: Callable[[], str]
    authorizer: GuildAuthorizer  # a decisão por servidor, reconferida a cada escrita (``fresh=True``)
    settings_service: SettingsService  # os mesmos serviços do painel genérico (e os mesmos locks)
    account_service: AccountService
    idempotency: IdempotencyStore
    erase_tokens: SignedTokens  # preso à subchave ``erasure`` (``api/signing.py``): o ``confirm_token`` do apagamento
    radio_page: RadioPage  # B4: instâncias da API (``runtime.py``), não do pool: só dividem o cache de nomes entre as rotas da API
    stations_page: StationsPage
    jukebox_service: JukeboxService  # preso à subchave ``jukebox`` (``api/signing.py``), nunca à ``cookie_secret``
    radio_setup_service: RadioSetupService  # preso à subchave ``radio_reset``
    member_authorizer: MemberAuthorizer  # T-660: a decisão de MEMBRO (cache e orçamento próprios; nunca a de gerente)
    player_refs: RefStore  # as músicas que cada pessoa achou pela busca e por link
    player_search: PlayerSearch
    player_covers: PlayerCovers
    playlists: Optional[UserPlaylists] = (
        None  # ``None``: as playlists de cada pessoa estão desligadas e as rotas não existem
    )
    linked_accounts: Optional[LinkedAccounts] = (
        None  # ``None``: as contas ligadas estão desligadas e as rotas não existem
    )
    discover: Optional[Discover] = None  # ``None``: as listas de descobrir estão desligadas e as rotas não existem
    similar: Optional[SimilarList] = None  # os dois da home nascem com ``discover``
    mixes: Optional[Mixes] = None
    activity: Optional[ActivityInstances] = None  # ``None``: a Activity está desligada e a rota que a abre não existe
    live_links: LiveLinks = field(default_factory=LiveLinks)  # as conexões abertas do estado ao vivo do player

    def iso_at(self, store_instant: float) -> str:
        """Um instante do relógio do store (``SessionStore.now()``, epoch: a fonte única do C3) como data ISO 8601 em UTC
        (``2026-11-11T12:00:00Z``). Nenhum outro relógio entra na conta."""
        return datetime.fromtimestamp(store_instant, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
