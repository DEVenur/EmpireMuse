"""Liga o modo externo ao bot: valida a configuração, cria o estado compartilhado e sobe o listener (contrato T-456 §2 e §6)."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from empiremuse.api.activity_instances import ActivityInstances
from empiremuse.api.context import ApiContext
from empiremuse.api.idempotency import IdempotencyStore
from empiremuse.api.keys import ServiceKeys
from empiremuse.api.limits import ApiLimits
from empiremuse.api.linked_accounts import Consents, LinkedAccounts
from empiremuse.api.live import LiveLinks
from empiremuse.api.server import ApiHTTPServer, listen
from empiremuse.api.signing import PURPOSE_ERASURE, PURPOSE_JUKEBOX, PURPOSE_RADIO_RESET, derive_key
from empiremuse.api.settings import (
    SIGNING_SECRET_KEY,
    ExternalPanelConfigError,
    external_panel_requested,
    load_external_panel_settings,
)
from empiremuse.config_loader import resolve_port
from empiremuse.panel.authz import GuildAuthorizer
from empiremuse.panel.member_authz import MemberAuthorizer
from empiremuse.panel.oauth import make_client_provider
from empiremuse.panel.services.tokens import SignedTokens
from empiremuse.panel.services.jukebox import JukeboxService
from empiremuse.panel.services.radio import RadioPage
from empiremuse.panel.services.radio_setup import RadioSetupService
from empiremuse.panel.services.radio_stations import StationsPage
from empiremuse.panel.sessions import ActivitySessionStore
from empiremuse.panel.settings import PanelConfigError, load_session_limits
from empiremuse.panel.state import SessionSecret, ensure_panel_state
from empiremuse.player.discover import Discover
from empiremuse.player.linked_lists import LinkedLists, channel_extractor
from empiremuse.player.mixes import Mixes
from empiremuse.player.refs import RefStore
from empiremuse.player.search import PlayerSearch
from empiremuse.player.similar import SimilarList
from empiremuse.rules.cover import DEFAULT_COVER_HOSTS, parse_cover_hosts
from empiremuse.rules.user_playlists import limits_of
from empiremuse.utils.expiring import on_the_loop
from empiremuse.utils.music.audio_sources.spotify_profile import profile_reader
from empiremuse.utils.music.player_covers import PlayerCovers
from empiremuse.utils.track_counts import TrackCounts
from empiremuse.utils.user_connections import UserConnections
from empiremuse.utils.user_playlists import UserPlaylists
from empiremuse.version import image_version

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExternalApiStatus:
    """``blocked``: o modo externo foi pedido e falhou. Nem a API nem o painel genérico sobem, sem cair no genérico; o bot toca."""

    blocked: bool = False
    server: Optional[ApiHTTPServer] = None
    panel_url: str = ""  # destino validado; só existe se o listener abriu


def _bot_version() -> str:
    return str(image_version() or "dev")


def warn_if_relay_is_off(config: Mapping[str, Any]) -> None:
    """``RUN_RPC_SERVER`` desligado: o servidor web não sobe e, com ele, nem a API externa. Avisa alto em vez de calar."""
    if external_panel_requested(config):
        logger.error(
            "EXTERNAL_PANEL_* está preenchida, mas RUN_RPC_SERVER=false: o servidor web não sobe e a API do painel externo "
            "não abre. Ligue RUN_RPC_SERVER=true ou limpe as variáveis EXTERNAL_PANEL_*."
        )


def start_external_api(
    pool: Any,
    config: Optional[Mapping[str, Any]],
    *,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
) -> ExternalApiStatus:
    config = config or {}
    if not external_panel_requested(config):
        return ExternalApiStatus()
    try:
        settings = load_external_panel_settings(config, web_port=resolve_port(config.get("PORT")), now=wall_clock())
        limits = load_session_limits(config)
    except (ExternalPanelConfigError, PanelConfigError, ValueError) as error:
        logger.error("Painel externo desativado por configuração inválida; o bot segue sem painel e sem API: %s", error)
        return ExternalApiStatus(blocked=True)
    assert settings is not None  # ``external_panel_requested`` já foi conferido
    state = ensure_panel_state(
        pool,
        limits,
        clock=clock,
        session_clock=wall_clock,  # C3: o store (e as datas da API) no relógio de parede
        session_secret=SessionSecret(SIGNING_SECRET_KEY, settings.signing_secret),
    )
    refs = RefStore(clock, on_the_loop)
    search = PlayerSearch(pool, refs)
    counts: Optional[TrackCounts] = getattr(pool, "track_counts", None)
    discover = Discover(pool, counts, refs, search.unsafe_links, clock=clock) if counts and counts.enabled else None
    activity_store, live_links = ActivitySessionStore(state.session_store.now), LiveLinks()
    ctx = ApiContext(
        settings=settings,
        keys=ServiceKeys(settings.service_key, settings.previous_key, settings.previous_expires_at),
        store=state.session_store,
        activity_store=activity_store,
        limits=ApiLimits(clock),
        oauth_provider=make_client_provider(pool, settings),
        pool=pool,
        clock=clock,
        wall_clock=wall_clock,
        bot_version=_bot_version,
        authorizer=GuildAuthorizer(pool, clock=clock),
        settings_service=state.settings_service,
        account_service=state.account_service,
        idempotency=IdempotencyStore(clock, on_the_loop),
        erase_tokens=SignedTokens(derive_key(settings.signing_secret, PURPOSE_ERASURE), clock),
        radio_page=RadioPage(),  # sem trava própria (a das rádios vive em ``pool.radio``): só o cache de nomes
        stations_page=StationsPage(),
        # os serviços presos a uma chave de assinatura não ficam no estado do pool: cada consumidor os cria com a subchave dele
        jukebox_service=JukeboxService(
            state.task_runner,
            state.settings_service,
            derive_key(settings.signing_secret, PURPOSE_JUKEBOX),
            clock,
        ),
        radio_setup_service=RadioSetupService(derive_key(settings.signing_secret, PURPOSE_RADIO_RESET), clock),
        member_authorizer=MemberAuthorizer(pool, clock=clock),
        player_refs=refs,
        player_search=search,
        player_covers=PlayerCovers(parse_cover_hosts(config.get("COVER_HOSTS", DEFAULT_COVER_HOSTS))),
        playlists=UserPlaylists(pool, limits_of(config), wall_clock=wall_clock)
        if config.get("USER_PLAYLISTS")
        else None,
        linked_accounts=LinkedAccounts(
            UserConnections(pool, wall_clock=wall_clock),
            LinkedLists(
                channel_extractor(pool),
                lambda: profile_reader(config.get("COVER_HOSTS", DEFAULT_COVER_HOSTS)),
                clock=clock,
            ),
            Consents(clock),
        )
        if config.get("LINKED_ACCOUNTS")
        else None,
        discover=discover,
        similar=SimilarList(pool) if discover else None,
        mixes=Mixes(pool, wall_clock=wall_clock) if discover else None,
        activity=ActivityInstances(pool, activity_store, clock, on_end=live_links.poke)
        if config.get("ACTIVITY_ENABLED")
        else None,
        live_links=live_links,
    )
    try:
        server = listen(ctx, settings)
    except OSError as error:
        logger.error(
            "API do painel externo não abriu %s:%d (%s); o bot segue sem painel e sem API.",
            settings.bind,
            settings.port,
            type(error).__name__,
        )
        return ExternalApiStatus(blocked=True)
    register_user_listeners(state.session_store, ctx)  # só com o listener aberto
    # a tela ao vivo vê cada ação sem esperar o próximo segundo
    pool.player_control.add_change_listener(ctx.live_links.poke)
    pool.panel_api_server = server
    pool.player_covers = ctx.player_covers  # o encerramento do pool para as buscas em voo
    if ctx.mixes is not None:
        pool.mixes = ctx.mixes  # o encerramento do pool para a montagem
        ctx.mixes.start(pool.loop)
    if ctx.activity is not None:
        pool.activity_instances = ctx.activity  # o encerramento do pool para a reconferência
        ctx.activity.start(pool.loop)
    logger.info("API do painel externo ativa em %s:%d (/api/v1).", settings.bind, settings.port)
    return ExternalApiStatus(server=server, panel_url=settings.base_url)


def register_user_listeners(store: Any, ctx: ApiContext) -> None:
    """O que o apagamento de dados e o banimento (``destroy_user``) limpam em memória além das sessões: as respostas guardadas da
    ``Idempotency-Key``, as sessões da Activity, as músicas achadas pela busca do player e as das listas da home, os consentimentos e as listagens das
    contas ligadas e as decisões de servidor em cache do ``GuildAuthorizer`` e do ``MemberAuthorizer``. O ``hardreset`` descarta também as
    sessões da Activity, essas músicas, os mixes, o das contas ligadas e todas as respostas guardadas (``forget_all``): nenhuma resposta
    de antes volta depois de um novo login."""
    store.add_reset_listener(ctx.activity_store.forget_all)
    store.add_reset_listener(ctx.idempotency.purge_all)
    store.add_reset_listener(ctx.player_search.forget_all)
    if (discover := getattr(ctx, "discover", None)) is not None:
        store.add_user_listener(lambda user_id: discover.forget_user(int(user_id)))
    if (mixes := getattr(ctx, "mixes", None)) is not None:
        store.add_reset_listener(mixes.forget_all)
    if (activity := getattr(ctx, "activity", None)) is not None:
        store.add_reset_listener(activity.forget_all)
    store.add_user_listener(ctx.activity_store.destroy_user)
    store.add_user_listener(ctx.idempotency.purge_user)
    store.add_user_listener(lambda user_id: ctx.player_search.forget_user(int(user_id)))
    if (linked := ctx.linked_accounts) is not None:
        store.add_reset_listener(linked.forget_all)
        store.add_user_listener(lambda user_id: linked.forget_user(int(user_id)))
    store.add_user_listener(ctx.authorizer.purge_user)
    store.add_user_listener(ctx.member_authorizer.purge_user)
