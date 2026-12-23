"""O modo rádio da Jukebox (T-434 J2a, §2): o ÚNICO dono de ``player.radio_mode``, ``radio_vote``, ``radio_epoch`` e do token do relay.

Estados do player: M (música ou ocioso) e R (ao vivo). Toda transição, voto, passagem, expiração e queda roda sob ``player.radio_lock`` e
refaz a porta (``rules.radio_mode.gate``) e as pré-condições lá dentro [m3]. O que chega de fora é só o uuid da estação (relido pelo
diretório, s6) e o ``nonce`` do botão de voto (que não autoriza nada, s2). Nada de ``user_id`` com estação no log [m7].
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple, Optional, Union

import disnake

from empiremuse.player.authority import real_dj
from empiremuse.player.call import bot_channel, read_guild_data, read_standing
from empiremuse.player.preparing import request_of
from empiremuse.rules.icy import TITLE_LIMIT as ICY_TITLE_LIMIT
from empiremuse.rules.radio_mode import (
    LIVE_RETRY_S,
    VOTE_CAP_DEFAULT,
    VOTE_TTL_S,
    Actor,
    Decision,
    Gate,
    PlayerState,
    Target,
    cooldown_wait,
    gate,
    next_retry,
    over_songs,
    quorum,
    switch_wait,
    vote_passes,
)
from empiremuse.rules.radio_stations import Station, valid_uuid
from empiremuse.rules.servers import approval_on
from empiremuse.rules.skip_vote import SongVotes
from empiremuse.rules.text import stored_text
from empiremuse.utils.music.live_mark import mark_live
from empiremuse.utils.radio.directory import DirectoryError
from empiremuse.utils.radio.jukebox_errors import DJ_ONLY, Refused, Reply
from empiremuse.utils.radio.jukebox_station import JukeboxStationMixin
from empiremuse.utils.radio.live import StationFailure
from empiremuse.utils.radio.live_play import LOCAL_NODE, LocalNodeUnavailable, local_node, open_stream

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool
    from empiremuse.utils.radio import RadioHub

logger = logging.getLogger(__name__)

FLOW_WAIT_S = 25.0  # como a 24 h: o primeiro áudio tem de chegar ao Lavalink neste prazo


class _Reading(NamedTuple):
    """O que uma nova tentativa leu fora do lock."""

    premium: bool = True
    station: Optional[Station] = None
    error: Optional[Exception] = None


@dataclass
class RadioMode:
    """O ao vivo que a Jukebox toca agora. Nome e título guardados SEM escape de markdown e já sem link nem menção (MJ1).

    Só o controlador lê isto: carrega token, faixa e tarefas. As telas leem ``JukeboxRadio.view`` (§1.5.1)."""

    uuid: str
    name: str  # o nome do diretório, como veio (escapado por ``check_station``): o destino usa ``stored_text``
    country: str
    starter_id: int
    started_at: float  # relógio de parede: "no ar há {n} min"
    favicon: str = ""  # https já limpo pelo diretório; nunca vai cru para embed, componente ou painel (s5)
    codec: str = ""
    bitrate: int = 0
    place_node: Optional[str] = None  # nó da árvore de local, quando a estação veio do seletor por local
    title: str = ""  # título ICY, sem escape
    attempt: int = 0
    retry_at: Optional[float] = None  # relógio de parede da próxima tentativa
    on_air: bool = False  # o áudio chegou (``wait_flowing``); False na abertura e na reconexão
    token: Optional[str] = None
    track: Any = None  # ``None`` = abertura ou reconexão em curso: o player não age sobre o modo (rev. 3.3)
    on_air_since: Optional[float] = None  # relógio do controlador: zera as tentativas (``RETRY_RESET_S``)
    fault: bool = False  # alguma tentativa falhou por culpa da estação: conta UMA vez na saúde ao esgotar (Q5)
    retry_task: Optional[asyncio.Task] = None
    status_task: Optional[asyncio.Task] = None


@dataclass
class RadioVote:
    nonce: str
    author_id: int
    target: Target
    uuid: Optional[str]  # o alvo guardado AQUI, nunca no botão
    station_name: str
    epoch: int
    expires_at: float = 0.0  # relógio de parede, para ``<t:..:R>``
    deadline: float = 0.0  # relógio monotônico: um clique que esperou o lock depois do prazo não conta
    voters: set[int] = field(default_factory=set)
    place_node: Optional[str] = None
    uncapped: bool = (
        False  # rádio ao vivo no lugar de músicas: metade da call, sem o limite de ``VOTE_SKIP_AMOUNT`` (núcleo 4b)
    )
    message: Any = None
    task: Optional[asyncio.Task] = None


class VoteView(NamedTuple):
    """A votação aberta como a tela a mostra (§1.5.1): sem votantes, autor nem ``nonce`` (m7)."""

    target: Target
    votes: int  # votos válidos agora (``voter_ok`` de cada votante, recalculado)
    needed: int  # quórum agora (Q1)
    expires_at: float


class RadioView(NamedTuple):
    """A cópia imutável do modo rádio que a apresentação lê (§1.5.1): sem token, URL, faixa, tarefa nem ``starter_id``."""

    uuid: str
    name: str
    title: str
    country: str
    place_node: Optional[str]
    favicon: str
    codec: str
    bitrate: int
    since: float
    on_air: bool
    attempt: int
    retry_at: Optional[float]
    vote: Optional[VoteView]


def _hears(member: Any) -> bool:
    voice = getattr(member, "voice", None)
    return voice is not None and not (getattr(voice, "self_deaf", False) or getattr(voice, "deaf", False))


def eligible_humans(player: Any) -> list[Any]:
    """Quem conta na votação da rádio [m5]: as pessoas na call do bot agora, sem ``self_deaf`` nem ``deaf``, lidas do cache do bot que toca.
    Ninguém enquanto o shard do servidor está fora (o cache pode estar velho: nada passa nem é recusado por ele)."""
    if not player.bot.gateway_up(player.guild_id):
        return []
    channel = bot_channel(player.bot, player.guild_id)
    return [m for m in getattr(channel, "members", ()) if not getattr(m, "bot", False) and _hears(m)]


def voter_ok(member: Any, player: Any) -> bool:
    """O ÚNICO predicado de elegível: vale para votar e para o quórum. ``member`` só diz quem é; a voz é a de agora."""
    return member is not None and any(m.id == member.id for m in eligible_humans(player))


def live_member(player: Any, user_id: int) -> Any:
    """A pessoa como o bot que toca a vê agora (``None``: ele não a vê)."""
    guild = player.bot.get_guild(player.guild_id)
    return guild.get_member(user_id) if guild is not None else None


def _changed(player: Any) -> None:
    """O gancho único da apresentação (§1.5.1): algo que a visão mostra mudou. Quem desenha decide o debounce."""
    hook = getattr(player, "radio_view_changed", None)
    if callable(hook):
        with suppress(Exception):
            hook()


class JukeboxRadio(JukeboxStationMixin):
    """``pool.radio.jukebox``: o modo rádio ao vivo (R) e, pelo mixin, a estação (S, J2b). Relógio, parede e espera injetáveis (os testes não dormem)."""

    def __init__(
        self,
        pool: BotPool,
        hub: RadioHub,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.pool, self.hub = pool, hub
        self.now, self.wall, self.sleep = clock, wall, sleep
        self._tasks: set[asyncio.Task] = set()
        self._load_failed: dict[int, float] = {}  # servidor sem player -> quando a carga da estação falhou
        self._lookup_refused: dict[int, float] = {}  # pessoa -> quando o diretório recusou a estação que ela pediu

    _changed = staticmethod(_changed)

    # ------------------------------------------------------------------ apoio

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def close(self) -> None:
        """Encerramento do pool: prazos de voto, voltas e fechamentos de mensagem não sobrevivem aos bots."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def vote_cap(self) -> int:
        config = getattr(self.pool, "config", None)
        value = config.get("VOTE_SKIP_AMOUNT") if isinstance(config, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else VOTE_CAP_DEFAULT

    @staticmethod
    def _tr(player: Any) -> Callable[..., str]:
        return player.tr

    @staticmethod
    def state_of(player: Any) -> PlayerState:
        return PlayerState(
            playing=player.current is not None or player.locked,  # a que ainda carrega já saiu da fila
            queued=bool(player.queue),
            radio=player.radio_mode is not None,
            station=getattr(player, "station", None) is not None,
        )

    @staticmethod
    async def _guild_data(bot: Any, guild_id: int) -> Any:
        """A configuração do servidor, com prazo: quem lê segura o ``radio_lock`` ou a vaga de criação do player."""
        try:
            return await read_guild_data(bot, guild_id)
        except TimeoutError:
            raise Refused("player.control.bot_unavailable") from None

    async def _actor(self, member: Any, player: Any, guild_data: Any = None) -> Actor:
        from empiremuse.utils.music.checks import can_act_as_dj

        guild_data = guild_data or await self._guild_data(player.bot, player.guild.id)
        return Actor(is_dj=can_act_as_dj(member, player, guild_data), restricted=bool(player.restrict_mode))

    @staticmethod
    def _only_dj(member: Any, player: Any, bot: Any, guild_id: int, guild_data: Any) -> bool:
        """O servidor pede a aprovação do DJ para as músicas e esta pessoa não é um: rádio e estação não são dela, nem por votação."""
        if not approval_on(guild_data):
            return False
        channel = bot_channel(bot, guild_id) or getattr(getattr(member, "voice", None), "channel", None)
        return not real_dj(read_standing(member, player, channel, guild_data))

    async def check_dj(self, member: Any, bot: Any, guild_id: int, player: Any = None) -> None:
        """Confere o DJ antes de criar ou reconectar o player."""
        if self._only_dj(member, player, bot, guild_id, await self._guild_data(bot, guild_id)):
            raise Refused(DJ_ONLY)

    async def _check_vote_allowed(self, player: Any, vote: RadioVote) -> None:
        """A aprovação do DJ ligada durante a votação: a de quem não é DJ não liga mais a rádio nem a estação."""
        guild_data = await self._guild_data(player.bot, player.guild.id)
        author = player.guild.get_member(vote.author_id)
        if approval_on(guild_data) and (
            author is None or self._only_dj(author, player, player.bot, player.guild_id, guild_data)
        ):
            raise Refused(DJ_ONLY)

    async def _entry_checks(self, guild_id: int, channel_id: Optional[int], bot: Any) -> None:
        """As pré-condições de entrar em R, refeitas em cada efeito (início, troca, passagem do voto): premium, P12 e nó local."""
        if channel_id is None:
            raise Refused("player.you_must_join_a_voice_2")
        if await self.hub.premium.fresh(guild_id) is None:
            raise Refused("radio.refused.no_premium")
        if self.hub.manager.running_in(guild_id, channel_id):
            raise Refused("jukebox.radio.has_24h")  # P12: a call já tem uma rádio 24 h
        try:
            local_node(bot)
        except LocalNodeUnavailable:
            raise Refused("jukebox.radio.no_local_node") from None

    # ------------------------------------------------------------------ entrar (M → R) e trocar (R → R)

    async def check_live(self, guild_id: int, channel_id: Optional[int], bot: Any, uuid: str) -> None:
        """O que se confere antes de criar um player para a rádio: a estação, premium, 24 h na call e nó local."""
        if not valid_uuid(uuid):
            raise Refused("radio.live.not_found")
        await self._entry_checks(guild_id, channel_id, bot)
        if self.hub.health.unavailable(uuid):
            raise Refused("radio.refused.station_down")

    async def live_access(self, member: Any, bot: Any, guild_id: int, channel_id: int, player: Any = None) -> Decision:
        """O que um ``radio_play`` desta pessoa faria agora, sem efeito nenhum: ``DIRECT``, ``VOTE`` ou a recusa (``Refused``). A leitura do
        premium usa o cache; quem toca confere tudo de novo."""
        if await self.hub.premium.get(guild_id) is None:
            raise Refused("radio.refused.no_premium")
        if self.hub.manager.running_in(guild_id, channel_id):
            raise Refused("jukebox.radio.has_24h")
        try:
            local_node(bot)
        except LocalNodeUnavailable:
            raise Refused("jukebox.radio.no_local_node") from None
        if player is None:
            await self.check_dj(member, bot, guild_id)
            return Decision.DIRECT
        decision, _ = await self._live_gate(member, player)
        if decision.decision is Decision.DENY:
            raise Refused(decision.reason)
        if decision.decision is Decision.VOTE:
            self._may_open_vote(player, member)
        return decision.decision

    async def request_live(self, inter: Any, uuid: str, *, place_node: Optional[str] = None) -> Reply:
        """ "Tocar na minha call" (picker, busca, ``/fav_manager``): o texto de volta. ``Refused`` traz a recusa."""
        return await self._as_request(inter, self._request_live(inter, uuid, place_node))

    async def _as_request(self, inter: Any, work: Awaitable[Reply]) -> Reply:
        """O pedido de um botão, do começo ao fim: recusado, desfaz o player que ele mesmo criou."""
        refused = True
        try:
            reply = await work
            refused = False
            return reply
        finally:
            await self.pool.player_control.preparing.finish(request_of(inter), refused=refused)

    async def _request_live(self, inter: Any, uuid: str, place_node: Optional[str]) -> Reply:
        from empiremuse.utils.music.checks import has_radio_player, is_radio_only, pick_request_bot

        if not valid_uuid(uuid):
            raise Refused("radio.live.not_found")
        guild_id, member = inter.guild_id, inter.author
        voice = getattr(getattr(member, "voice", None), "channel", None)
        if voice is None:
            raise Refused("player.you_must_join_a_voice_2")
        bot = pick_request_bot(self.pool, guild_id, member)
        if bot is None or is_radio_only(bot) or has_radio_player(bot, guild_id):
            raise Refused("player.all_music_bots_are_in")  # nunca o só-rádio nem o da 24 h (A4)
        await self.check_live(guild_id, voice.id, bot, uuid)
        player = bot.music.players.get(guild_id)
        if player is None or player.is_closing:  # o que está saindo libera a vaga de criação quando acaba
            await self.check_dj(member, bot, guild_id)
            player = await self._create_player(inter, bot, voice)
        else:
            self._still_in_call(player, voice.id)
            self.pool.player_control.preparing.mark(player, request_of(inter))
        return await self.play_live(member, player, uuid, place_node=place_node)

    async def play_live(self, member: Any, player: Any, uuid: str, *, place_node: Optional[str] = None) -> Reply:
        """A rádio ao vivo no player da call de ``member`` (já conferida por ``check_live``): a porta, a votação ou o começo, tudo sob o lock."""
        guild_id, bot = player.guild_id, player.bot
        member = live_member(player, member.id) or member
        vetted: Optional[Station] = None  # conferida para abrir a votação
        fresh: Optional[Station] = None  # relida para tocar agora
        # as leituras da estação (diretório e DNS) ficam fora do lock; a cada volta tudo é conferido de novo
        while True:
            async with player.radio_lock:
                if player.is_closing:
                    raise Refused("jukebox.radio.player_closed")
                # dentro do lock, de novo: quem pediu está AGORA na call deste player (Minor 3); a P12 olha essa call
                channel_id = self._requester_channel(member, player)
                wait = max(switch_wait(player.radio_switched_at, self.now()), self._lookup_wait(member.id))
                if wait > 0:
                    raise Refused(
                        "jukebox.radio.switch_wait", retry_after=wait
                    )  # [s1, S3]: vale também para começos seguidos
                if fresh is not None:
                    await self._entry_checks(guild_id, channel_id, bot)
                # a porta por último: músicas de outras pessoas podem ter entrado durante as leituras (o serviço usa outro lock). Entre ela
                # e o descarte da fila não há espera
                opened = await self._live_decision(member, player, uuid, place_node, fresh or vetted)
                if opened is Decision.VOTE:  # falta a estação para abrir a votação
                    read, to_play = self.hub.directory.playable, False
                elif opened is not None:
                    return opened
                elif fresh is not None:
                    await self._start(player, fresh, starter_id=member.id, place_node=place_node)
                    return "jukebox.radio.started", {"station": stored_text(fresh.name, 80)}
                else:
                    # antes da leitura: um pedido recusado não a gasta (S2)
                    await self._entry_checks(guild_id, channel_id, bot)
                    read, to_play = self.hub.directory.fresh_for_play, True
            station = await self._look_up(member.id, uuid, read)
            if to_play:
                fresh = station
            else:
                vetted = station

    async def _live_decision(
        self, member: Any, player: Any, uuid: str, place_node: Optional[str], station: Optional[Station]
    ) -> Union[Reply, Decision, None]:
        """A porta da rádio ao vivo, sob o lock: recusa (``Refused``), voto aberto (a resposta), ``Decision.VOTE`` (falta ler a ``station``
        para abrir o voto) ou ``None`` (pode começar). O ``None`` vale para o estado de agora: nada espera depois de ele ser lido."""
        decision, songs = await self._live_gate(member, player)
        if player.is_closing:
            raise Refused("jukebox.radio.player_closed")
        if decision.decision is Decision.DENY:
            raise Refused(decision.reason)
        if decision.decision is Decision.DIRECT:
            return None
        name = station.name if station is not None else ""
        vote = self._new_vote(player, member, Target.LIVE, uuid, name, place_node=place_node)
        vote.uncapped = songs
        # sozinho (ou o único elegível): n = 1, passa no ato e segue como DJ (Q1)
        if self._passes(player, vote):
            return None
        return Decision.VOTE if station is None else await self._post_vote(player, vote)

    async def _live_gate(self, member: Any, player: Any) -> tuple[Gate, bool]:
        """A porta da rádio ao vivo e se ela entraria no lugar de músicas (então quem só começou o player não é DJ, núcleo 4b). O estado é
        lido depois da única espera, então a porta vale para o player de agora."""
        from empiremuse.utils.music.checks import can_act_as_dj

        guild_data = await self._guild_data(player.bot, player.guild.id)
        state = self.state_of(player)
        songs = over_songs(state, Target.LIVE)
        if self._only_dj(member, player, player.bot, player.guild_id, guild_data):
            return Gate(Decision.DENY, DJ_ONLY), songs
        if songs:
            is_dj = real_dj(read_standing(member, player, bot_channel(player.bot, player.guild_id), guild_data))
        else:
            is_dj = can_act_as_dj(member, player, guild_data)
        return gate(Actor(is_dj=is_dj, restricted=bool(player.restrict_mode)), state, Target.LIVE), songs

    @staticmethod
    def _player_channel_id(player: Any) -> Optional[int]:
        channel = getattr(getattr(getattr(player.guild, "me", None), "voice", None), "channel", None)
        if channel is not None:
            return channel.id
        channel_id = getattr(player, "channel_id", None)
        return int(channel_id) if channel_id else None

    def _still_in_call(self, player: Any, channel_id: int) -> None:
        """Um player que já existia e cujo bot saiu da call não recebe a rádio: quem o reconecta é o próprio player. Não vale para o que
        o pedido acabou de criar, que pode ainda não aparecer na call no cache. Noutra call, quem recusa é o ``_requester_channel``."""
        if bot_channel(player.bot, player.guild_id) is None and self._player_channel_id(player) == channel_id:
            raise Refused("player.control.bot_unavailable")

    def _requester_channel(self, member: Any, player: Any) -> int:
        """A call do player, se quem pediu está nela agora (lido do bot que toca); senão ``Refused`` (dois pedidos de calls diferentes no
        mesmo bot livre). Com o bot sem conexão naquele servidor o cache pode estar velho: nada vale."""
        if not player.bot.gateway_up(player.guild_id):
            raise Refused("player.control.bot_unavailable")
        voice = getattr(getattr(live_member(player, member.id), "voice", None), "channel", None)
        if voice is None:
            raise Refused("player.you_must_join_a_voice_2")
        if self._player_channel_id(player) != voice.id:
            raise Refused("jukebox.radio.other_call")
        return voice.id

    def _lookup_wait(self, user_id: int) -> float:
        """Uma busca recusada conta como uma troca, só para quem pediu: não há player em que guardar, e os outros não esperam por ela."""
        return switch_wait(self._lookup_refused.get(user_id), self.now())

    async def find_station(self, user_id: int, uuid: str) -> Station:
        """A estação existe e o diretório responde: conferido antes de criar um player para ela."""
        if (wait := self._lookup_wait(user_id)) > 0:
            raise Refused("jukebox.radio.switch_wait", retry_after=wait)
        return await self._look_up(user_id, uuid, self.hub.directory.playable)

    async def _look_up(self, user_id: int, uuid: str, read: Callable[[str], Awaitable[Optional[Station]]]) -> Station:
        refused = "radio.live.not_found"
        try:
            if (station := await read(uuid)) is not None:
                return station
        except DirectoryError:
            refused = "radio.owner.unavailable"  # o diretório não respondeu: não é culpa da estação
        waiting = {user: at for user, at in self._lookup_refused.items() if self._lookup_wait(user) > 0}
        self._lookup_refused = waiting | {user_id: self.now()}
        raise Refused(refused)

    async def _create_player(self, inter: Any, bot: Any, voice: Any, *, local: bool = True) -> Any:
        """O player novo da Jukebox conectado na call de quem pediu; no nó local para o ao vivo (o relay só atende o Lavalink deste host),
        no melhor nó para a estação (``local=False``)."""
        from empiremuse.utils.music.checks import update_attr

        cog = bot.get_cog("Music")
        guild = bot.get_guild(inter.guild_id)
        if cog is None or guild is None:
            raise Refused("player.all_music_bots_are_in")
        update_attr(inter, bot, guild)
        guild_data = await self._guild_data(bot, guild.id)
        channel = bot.get_channel(inter.channel_id) or inter.channel
        player = await cog.create_player(
            inter=inter,
            bot=bot,
            guild=guild,
            guild_data=guild_data,
            channel=channel,
            node=local_node(bot) if local else None,
        )
        if player.is_closing:
            raise Refused("jukebox.radio.player_closed")
        if not player.is_connected:
            await cog.do_connect(
                inter,
                channel=bot.get_channel(voice.id) or voice,
                check_other_bots_in_vc=guild_data["check_other_bots_in_vc"],
                bot=bot,
                me=guild.me,
            )
        return player

    async def _start(self, player: Any, station: Station, *, starter_id: int, place_node: Optional[str] = None) -> None:
        """M → R ou R → R, já sob o lock, com as pré-condições conferidas e a estação relida. Descarta fila, autoplay e repetir (G1) e abre o
        fluxo. O descarte e o modo novo vêm juntos, antes da primeira espera: o que a porta viu é o que sai, e um pedido de música que chega
        depois encontra a rádio e é recusado, em vez de sumir com a fila."""
        if player.is_closing:
            # destruído durante as leituras: ``forget`` já rodou e não veria o modo novo (CodeRabbit, PR 270)
            raise Refused("jukebox.radio.player_closed")
        previous = player.radio_mode
        self._bump(player)
        discarded = len(player.queue)
        player.queue.clear()
        player.queue_autoplay.clear()
        player.loop = False
        player.station = None  # M/S → R: a estação desliga (R e S são exclusivos)
        mode = RadioMode(
            uuid=station.uuid,
            name=station.name,
            country=station.country,
            starter_id=starter_id,
            started_at=self.wall(),
            favicon=station.favicon,
            codec=station.codec,
            bitrate=station.bitrate,
            place_node=place_node,
        )
        player.radio_mode = mode
        player.radio_switched_at = self.now()
        _changed(player)
        try:
            # a sessão de antes acaba antes da primeira espera: um cancelamento nela não a deixa aberta
            if previous is not None:
                self._cancel_tasks(previous)
                await self._revoke(previous)
            self._drop_vote(player)  # uma transição real anula o voto aberto e fecha a mensagem dele (m2, MI1)
            player.votes = SongVotes()  # também os que chegaram durante as esperas acima
            if player.radio_mode is not mode:
                raise Refused("jukebox.radio.player_closed")  # o player foi destruído durante a limpeza
            await self._to_local(
                player
            )  # parar ANTES de trocar de nó: nada da faixa velha é reenviado ao nó local (m1)
            if player.radio_mode is not mode:
                raise Refused("jukebox.radio.player_closed")  # o player foi destruído durante a espera (m5)
            await self._open(player, mode, station)
        except Refused:
            await self._abort(player, mode)
            raise
        except StationFailure:
            await self._abort(player, mode)
            raise Refused("radio.refused.station_down") from None
        except LocalNodeUnavailable:
            await self._abort(player, mode)
            raise Refused("jukebox.radio.no_local_node") from None
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log (R-12)
            logger.warning("Modo rádio da Jukebox não abriu (%s)", type(error).__name__)
            await self._abort(player, mode)
            raise Refused("radio.owner.unavailable") from None
        except asyncio.CancelledError:
            # o modo desta tentativa não fica instalado sem fluxo; o cancelamento segue
            with suppress(Exception):
                await self._abort(player, mode)
            raise
        logger.info("Modo rádio da Jukebox iniciado (%d música(s) descartada(s) da fila)", discarded)

    async def _abort(self, player: Any, mode: RadioMode) -> None:
        """A abertura falhou: ocioso se o modo ainda é este; se o player foi destruído no meio (``forget``), só a ficha é revogada (m5)."""
        if player.radio_mode is mode and not player.is_closing:
            await self._to_idle(player, mode)
            return
        self._cancel_tasks(mode)
        await self._revoke(mode)

    @staticmethod
    async def _to_local(player: Any) -> None:
        """Para o que toca e leva o player ao nó LOCAL (o relay só atende o Lavalink deste host, R-8)."""
        if player.current is not None:
            await player.stop()  # o fim (STOPPED) é consumido pelo modo rádio: nada de próxima música
            if player.current is not None:
                await player.stop()  # uma música que já carregava começou durante a parada, e ``stop`` não a tira
            player.votes = SongVotes()  # os que chegaram durante a parada eram do que tocava
        if player.node is None or player.node.identifier != LOCAL_NODE:
            local_node(player.bot)
            await player.change_node(LOCAL_NODE)

    async def _open(self, player: Any, mode: RadioMode, station: Station) -> None:
        def keep(token: str) -> None:
            mode.token = token

        def on_track(track: Any) -> None:
            mark_live(track)  # a marca vale na própria faixa, mesmo depois de ``radio_mode = None`` (m1)
            mode.track = track

        mode.on_air = False
        track = await open_stream(
            self.hub,
            player.bot,
            player,
            station,
            on_title=lambda title: self._on_title(player, mode, title),
            author=self._author(player, mode),
            keep_token=keep,
            release=lambda: self._revoke(mode),
            still_wanted=lambda: player.radio_mode is mode,
            flow_wait=FLOW_WAIT_S,
            on_track=on_track,
        )
        if mode.track is not track:
            # o fluxo caiu enquanto o relay esperava o áudio (``on_stream_lost`` tirou a faixa): não fica "no ar" sem fluxo
            with suppress(Exception):
                await player.stop()
            await self._revoke(mode)
            raise RuntimeError("o fluxo caiu durante a abertura")
        mode.on_air_since = self.now()
        mode.on_air, mode.retry_at = True, None
        _changed(player)

    def _author(self, player: Any, mode: RadioMode) -> str:
        return mode.title or str(self._tr(player)("radio.live.status_author"))

    def _on_title(self, player: Any, mode: RadioMode, title: str) -> None:
        """O título do fluxo chega do relay já limpo (R-11, ``clean_title``): guardado SEM escape e sem link nem menção (MJ1)."""
        if player.radio_mode is not mode:
            return
        mode.title = stored_text(title, ICY_TITLE_LIMIT, markdown=False) if title else ""
        _changed(player)
        track = mode.track
        if track is None or track.author == self._author(player, mode):
            return
        track.author = self._author(player, mode)
        if mode.status_task is None or mode.status_task.done():
            mode.status_task = self._spawn(self._refresh_status(player))

    @staticmethod
    async def _refresh_status(player: Any) -> None:
        try:
            await player.update_stage_topic(reconnect=False)
        except Exception as error:  # noqa: BLE001 - o status do canal é conveniência: só o tipo vai ao log (R-12)
            logger.warning("Status do canal do modo rádio não atualizado (%s)", type(error).__name__)

    # ------------------------------------------------------------------ sair (R → M e R → ocioso)

    @staticmethod
    def _bump(player: Any) -> None:
        """Outra coisa vai tocar. Os votos de uma rádio não valem para o que vem depois dela; os de uma música que continua (a estação
        espera ela acabar) valem."""
        player.radio_epoch += 1
        if player.radio_mode is not None or player.current is None:
            player.votes = SongVotes()

    @staticmethod
    def _cancel_tasks(mode: RadioMode) -> None:
        for task in (mode.retry_task, mode.status_task):
            if task is not None and not task.done() and task is not asyncio.current_task():
                task.cancel()

    async def _revoke(self, mode: RadioMode) -> None:
        token, mode.token = mode.token, None
        if token is not None:
            with suppress(Exception):
                await self.hub.relay.revoke(token)

    async def _leave(self, player: Any, mode: Optional[RadioMode] = None) -> None:
        """Tira o player de R (sob o lock): ``radio_mode = None``, revoga o token, cancela voto e tarefas. Não toca nada.
        Daqui até quem chama parar o player nada espera a rede: fora de R, o fim do ao vivo que ainda toca começaria outra música."""
        mode = mode or player.radio_mode
        if mode is None:
            return
        self._bump(player)  # ainda em R: os votos dela caem aqui
        if player.radio_mode is mode:
            player.radio_mode = None
        self._cancel_tasks(mode)
        await self._revoke(mode)
        self._drop_vote(player)
        _changed(player)

    async def _to_idle(self, player: Any, mode: Optional[RadioMode] = None) -> None:
        """R → ocioso: sai de R e o player fica ocioso, SEM próximo item nem autoplay (§2.2). O resto da fila sai antes da primeira espera:
        uma música que chega durante as esperas é um pedido novo e toca no lugar do ao vivo."""
        from empiremuse.utils.music.models.playback_steps import go_idle

        live = player.current
        player.queue.clear()
        await self._leave(player, mode)
        if not player.queue:
            await go_idle(player)
        elif live is not None and player.current is live:
            await self._stop_live(player)
        if player.queue and player.current is None:
            await player.process_next()

    async def release(self, player: Any, mode: RadioMode) -> bool:
        """O player saiu de R por conta própria (a fila acabou, ⏭, ou uma música entrou no lugar do ao vivo). ``mode`` = o modo que o player
        viu: sob o lock, só sai se ele ainda é o de agora (rev. 3.3, achado M1), para um ``process_next`` atrasado nunca derrubar a rádio que
        acabou de abrir. ``True`` se saiu."""
        async with player.radio_lock:
            if player.radio_mode is not mode:
                return False
            await self._leave(player, mode)
            return True

    async def leave_preview(self, member: Any, player: Any) -> Optional[Decision]:
        """A PRÉVIA do pedido de música em R, só para o passo de confirmação escolher o texto: ``None`` fora de R, ``DIRECT`` (DJ, ou um voto que
        passaria no ato) ou ``VOTE``; ``Refused`` sem confirmação (modo restrito, voto aberto, autor em espera). Sem lock e sem efeito: a porta de
        verdade é ``leave_for_music``, refeita no clique."""
        if player.radio_mode is None:
            return None
        decision = gate(await self._actor(member, player), self.state_of(player), Target.LEAVE)
        if decision.decision is Decision.DENY:
            raise Refused(decision.reason)
        if decision.decision is Decision.VOTE:
            self._may_open_vote(player, member)
            if self._needed(player) > 1:
                return Decision.VOTE
        return Decision.DIRECT

    async def live_preview(self, member: Any, player: Any) -> bool:
        """O aviso ``warn.vote`` do passo "Estação escolhida": ``True`` se o clique abriria uma votação que não passa no ato. Só prévia."""
        if player is None or not self.state_of(player).busy:
            return False
        decision, songs = await self._live_gate(member, player)
        return decision.decision is Decision.VOTE and self._needed(player, uncapped=songs) > 1

    async def leave(self, member: Any, player: Any) -> None:
        """Parar a rádio sem pedir música, pela mesma porta: o player fica ocioso. ``Refused`` como em ``leave_for_music``."""
        await self._leave_by(member, player, self._to_idle)

    async def leave_for_music(
        self, member: Any, player: Any, *, still_valid: Callable[[], bool] = lambda: True
    ) -> None:
        """O ponto único de interceptação do pedido de música em R (§2.2): DJ sai na hora; membro abre o voto (plano B, Q3); modo restrito recusa.

        Volta normalmente quando o pedido pode seguir; ``Refused`` quando não pode (o voto foi aberto, ou a recusa). ``still_valid``: ainda é
        a rádio que a pessoa confirmou, perguntado depois da espera do lock; não é = ela segue, e nada muda."""
        await self._leave_by(member, player, self._leave_and_stop, still_valid)

    async def _leave_by(
        self,
        member: Any,
        player: Any,
        effect: Callable[[Any], Awaitable[None]],
        still_valid: Callable[[], bool] = lambda: True,
    ) -> None:
        member = player.guild.get_member(member.id) or member
        async with player.radio_lock:
            # antes do ``radio_mode``: ``forget`` zera o modo de um player destruído na espera do lock (Crivo S-2)
            if player.is_closing:
                raise Refused("jukebox.radio.player_closed")
            if player.radio_mode is None or not still_valid():
                return
            # o clique pode vir até 45 s depois do pedido (passo de confirmação): quem pediu ainda está na call do player (Sentinela N1)
            self._requester_channel(member, player)
            decision = gate(await self._actor(member, player), self.state_of(player), Target.LEAVE)
            if decision.decision is Decision.DENY:
                raise Refused(decision.reason)
            if decision.decision is Decision.VOTE:
                self._may_open_vote(player, member)
                vote = self._new_vote(player, member, Target.LEAVE, None, player.radio_mode.name)
                if not self._passes(player, vote):
                    key, fields = await self._post_vote(player, vote)
                    raise Refused(key, **fields)
            await effect(player)

    async def _leave_and_stop(self, player: Any) -> None:
        await self._leave(player)
        await self._stop_live(player)

    @staticmethod
    async def _stop_live(player: Any) -> None:
        player.last_track = None  # o fim (STOPPED) do ao vivo não leva a faixa ao histórico (m1)
        with suppress(Exception):
            await player.stop()  # o pedido segue e toca no lugar do ao vivo
        player.votes = SongVotes()  # os que chegaram durante a parada eram da rádio

    async def leave_for_back(self, player: Any, still_valid: Callable[[], bool] = lambda: True) -> None:
        """O ``back`` já decidido pelo ``PlayerControlService`` (DJ ou votação que passou), que segura o ``control_lock``: sai de R sem outra
        porta. ``still_valid``: o pedido ainda vale (quem agiu na call, a mesma rádio), perguntado depois da espera do lock; não vale = a
        rádio segue. Rádio que já acabou ou player fechado: nada."""
        async with player.radio_lock:
            if not still_valid():
                return
            if not player.is_closing and player.radio_mode is not None:
                await self._leave_and_stop(player)

    async def forget(self, player: Any) -> None:
        """O player foi destruído (``stop``, call vazia, saída do bot): revoga o token e cancela voto e tentativas, sem tarefa solta."""
        mode, player.radio_mode = player.radio_mode, None
        player.station = None
        self._bump(player)
        if mode is not None:
            self._cancel_tasks(mode)
            await self._revoke(mode)
        self._drop_vote(player)

    # ------------------------------------------------------------------ visão (§1.5.1)

    def vote_view(self, player: Any) -> Optional[VoteView]:
        """A votação aberta, também fora de R (entrar na rádio por votação)."""
        vote = getattr(player, "radio_vote", None)
        if vote is None:
            return None
        needed = self._needed(player, uncapped=self._over_songs(player, vote))
        return VoteView(vote.target, len(self._valid(player, vote)), needed, vote.expires_at)

    def view(self, player: Any) -> Optional[RadioView]:
        """A cópia imutável do modo rádio para as telas e as skins: ``None`` fora de R. Síncrona, sem lock e sem I/O (um passo só)."""
        mode = getattr(player, "radio_mode", None)
        if mode is None:
            return None
        return RadioView(
            uuid=mode.uuid,
            name=mode.name,
            title=mode.title,
            country=mode.country,
            place_node=mode.place_node,
            favicon=mode.favicon,
            codec=mode.codec,
            bitrate=mode.bitrate,
            since=mode.started_at,
            on_air=mode.on_air,
            attempt=mode.attempt if not mode.on_air else 0,
            retry_at=mode.retry_at,
            vote=self.vote_view(player),
        )

    # ------------------------------------------------------------------ votação (§2.3)

    def _drop_vote(self, player: Any) -> None:
        """Uma transição ou a destruição anula o voto aberto: cancela o prazo e fecha a mensagem ("A votação acabou. Nada mudou."), sem botão.
        A mensagem fecha numa tarefa própria: a transição nunca espera o Discord."""
        from empiremuse.utils.music import jukebox_ui

        vote = self._cancel_vote(player)
        if vote is not None:
            self._spawn(self._close_vote_message(vote, jukebox_ui.vote_expired(self._tr(player))))

    def _may_open_vote(self, player: Any, member: Any) -> None:
        """Pode abrir um voto agora? Um por player, o cooldown do autor depois de um expirado [m5], e o autor tem de poder votar (S6)."""
        if player.radio_vote is not None:
            raise Refused("jukebox.radio.vote.running")
        if (wait := cooldown_wait(player.radio_vote_expired.get(member.id), self.now())) > 0:
            raise Refused(
                "jukebox.radio.vote.cooldown", when=f"<t:{int(self.wall() + wait)}:R>", retry_after=wait
            )  # [m5]
        if not voter_ok(member, player):
            raise Refused("jukebox.radio.vote.not_eligible")

    def _cancel_vote(self, player: Any) -> Optional[RadioVote]:
        vote, player.radio_vote = player.radio_vote, None
        if (
            vote is not None
            and vote.task is not None
            and not vote.task.done()
            and vote.task is not asyncio.current_task()
        ):
            vote.task.cancel()
        return vote

    def _new_vote(
        self,
        player: Any,
        member: Any,
        target: Target,
        uuid: Optional[str],
        station_name: str,
        *,
        place_node: Optional[str] = None,
    ) -> RadioVote:
        """Um voto novo (ainda não guardado), já sob o lock. O pedido conta como o 1º voto."""
        self._may_open_vote(player, member)
        return RadioVote(
            nonce=secrets.token_hex(4),
            author_id=member.id,
            target=target,
            uuid=uuid,
            station_name=station_name,
            epoch=player.radio_epoch,
            expires_at=self.wall() + VOTE_TTL_S,
            deadline=self.now() + VOTE_TTL_S,
            voters={member.id},
            place_node=place_node,
        )

    async def _post_vote(self, player: Any, vote: RadioVote) -> Reply:
        """Guarda o voto, envia a mensagem no canal do player (menção só do autor) e arma o prazo de ``VOTE_TTL_S``."""
        from empiremuse.utils.music import jukebox_ui

        channel = player.text_channel
        if channel is None:
            raise Refused("radio.owner.unavailable")
        player.radio_vote = vote
        try:
            vote.message = await channel.send(
                **self._vote_payload(player, vote),
                allowed_mentions=disnake.AllowedMentions(
                    users=[disnake.Object(vote.author_id)], roles=False, everyone=False
                ),
            )
        except Exception as error:  # noqa: BLE001 - sem a mensagem não há votação; só o tipo vai ao log
            player.radio_vote = None
            logger.warning("Votação do modo rádio não enviada (%s)", type(error).__name__)
            raise Refused("radio.owner.unavailable") from None
        except asyncio.CancelledError:
            if player.radio_vote is vote:
                player.radio_vote = None  # sem mensagem nem prazo, o voto não pode bloquear os próximos pedidos
            raise
        if player.radio_vote is not vote:
            # anulado durante o envio (player destruído, transição): o fechamento já rodou sem a mensagem, então ela fecha aqui
            self._spawn(self._close_vote_message(vote, jukebox_ui.vote_expired(self._tr(player))))
            raise Refused("jukebox.radio.player_closed" if player.is_closing else "jukebox.radio.vote.expired")
        vote.task = self._spawn(self._expire_later(player, vote.nonce))
        _changed(player)
        return "jukebox.radio.vote.opened", {"channel": f"<#{channel.id}>", "seconds": VOTE_TTL_S}

    def _vote_payload(self, player: Any, vote: RadioVote) -> dict[str, Any]:
        from empiremuse.utils.music import jukebox_ui

        return jukebox_ui.vote_payload(
            self._tr(player),
            nonce=vote.nonce,
            author_id=vote.author_id,
            target=vote.target,
            station_name=vote.station_name,
            votes=len(self._valid(player, vote)),
            needed=self._needed(player, uncapped=self._over_songs(player, vote)),
            expires_at=vote.expires_at,
        )

    def _valid(self, player: Any, vote: RadioVote) -> set[int]:
        """Só contam os votos de quem AINDA passa em ``voter_ok`` (saiu da call ou ensurdeceu: deixa de contar)."""
        members = {m.id for m in eligible_humans(player)}
        return vote.voters & members

    def _over_songs(self, player: Any, vote: RadioVote) -> bool:
        """A votação tira músicas da call: as de quando ela abriu ou as que entraram depois (núcleo 4b)."""
        return vote.uncapped or over_songs(self.state_of(player), vote.target)

    def _needed(self, player: Any, *, uncapped: bool = False) -> int:
        return quorum(len(eligible_humans(player)), None if uncapped else self.vote_cap())

    def _passes(self, player: Any, vote: RadioVote) -> bool:
        cap = None if self._over_songs(player, vote) else self.vote_cap()
        return vote_passes(len(self._valid(player, vote)), len(eligible_humans(player)), cap)

    async def vote_click(self, inter: Any, nonce: str) -> Reply:
        """O clique em "✋ Votar": o player vem da call de quem clicou (``resolve_player``), o ``nonce`` só descarta voto velho."""
        from empiremuse.utils.music.checks import resolve_player

        resolved = resolve_player(self.pool, inter.guild_id, inter.author)
        if resolved is None:
            return "jukebox.radio.vote.over", {}
        _, player = resolved
        member = player.guild.get_member(inter.author.id) or inter.author
        async with player.radio_lock:
            vote = player.radio_vote
            if vote is None or not secrets.compare_digest(vote.nonce, str(nonce)):
                return "jukebox.radio.vote.over", {}
            if vote.epoch != player.radio_epoch:
                self._drop_vote(player)  # anulado, não expirado: sem o cooldown do autor (Crivo S1)
                return "jukebox.radio.vote.over", {}
            if self.now() >= vote.deadline:
                return "jukebox.radio.vote.over", {}  # fora do prazo: o encerramento recontará os votos já aceitos
            if not voter_ok(member, player):
                return "jukebox.radio.vote.not_eligible", {}
            if member.id in vote.voters:
                return "jukebox.radio.vote.already", {}
            vote.voters.add(member.id)  # DJ ou admin que vota conta como 1 voto comum
            if not self._passes(player, vote):
                await self._show_vote(player, vote)
                return "jukebox.radio.vote.counted", {}
            finish = await self._pass(player)
        if finish is not None:
            await finish()
        return "jukebox.radio.vote.counted", {}

    async def _show_vote(self, player: Any, vote: RadioVote) -> None:
        """A contagem nova na mensagem do voto."""
        try:
            await vote.message.edit(**self._vote_payload(player, vote), allowed_mentions=disnake.AllowedMentions.none())
        except Exception as error:  # noqa: BLE001 - o voto contou mesmo assim; só o tipo vai ao log
            logger.warning("Mensagem da votação do modo rádio não atualizada (%s)", type(error).__name__)
        _changed(player)

    async def _pass(self, player: Any) -> Optional[Callable[[], Awaitable[None]]]:
        """Passou (sob o lock): lê e limpa o voto de uma vez e executa o alvo como DJ, refazendo TODAS as pré-condições (§2.3). O ao vivo
        devolve o resto do trabalho, que quem chama roda DEPOIS de soltar o lock (a releitura da estação faz rede e DNS)."""
        from empiremuse.utils.music import jukebox_ui

        vote = self._cancel_vote(player)
        if vote is None:
            return None
        tr = self._tr(player)
        author = player.guild.get_member(vote.author_id)
        mention = getattr(author, "mention", f"<@{vote.author_id}>")
        try:
            if vote.epoch != player.radio_epoch:
                raise Refused("jukebox.radio.vote.expired")
            channel_id = self._player_channel_id(player)
            if vote.target is Target.LIVE and vote.uuid is not None:
                return partial(self._pass_live, player, vote, vote.uuid)
            if vote.target is Target.STATION and vote.uuid is not None:
                # premium, 24 h na call e a estação relida agora; o pool e o efeito saem do lock (o mixin fecha a mensagem)
                await self._pass_station(player, vote, channel_id)
                return None
            await self._to_idle(player)
            text = jukebox_ui.vote_passed_leave(tr, mention)
        except Exception as error:  # noqa: BLE001 - banco ou diretório fora (S1): a mensagem fecha mesmo assim; só o tipo vai ao log
            text = self._vote_failure(tr, error)
        await self._close_vote_message(vote, text, mention_id=vote.author_id if vote.target is Target.LEAVE else None)
        return None

    async def _pass_live(self, player: Any, vote: RadioVote, uuid: str) -> None:
        """A estação do voto relida sem o lock; com ele de volta, tudo é conferido de novo antes de a rádio começar."""
        from empiremuse.utils.music import jukebox_ui

        tr = self._tr(player)
        try:
            station = await self._look_up(vote.author_id, uuid, self.hub.directory.fresh_for_play)
            async with player.radio_lock:
                if vote.epoch != player.radio_epoch:
                    raise Refused("jukebox.radio.vote.expired")
                await self._entry_checks(player.guild.id, self._player_channel_id(player), player.bot)
                await self._check_vote_allowed(player, vote)
                if not self._passes(player, vote):
                    # durante as leituras alguém que votou saiu, ou entraram músicas que a call não votou tirar
                    raise Refused("jukebox.radio.vote.expired")
                await self._start(player, station, starter_id=vote.author_id, place_node=vote.place_node)
            text = jukebox_ui.vote_passed_live(tr, station.name)
        except Exception as error:  # noqa: BLE001 - como no ``_pass``
            text = self._vote_failure(tr, error)
        await self._close_vote_message(vote, text)

    @staticmethod
    def _vote_failure(tr: Any, error: Exception) -> str:
        from empiremuse.utils.music import jukebox_ui

        if isinstance(error, Refused):
            return jukebox_ui.vote_failed(tr, tr(error.key, **error.fields))
        logger.warning("Votação do modo rádio passou, mas o efeito falhou (%s)", type(error).__name__)
        return jukebox_ui.vote_failed(tr, tr("radio.owner.unavailable"))

    async def _expire(self, player: Any, vote: RadioVote) -> None:
        from empiremuse.utils.music import jukebox_ui

        if player.radio_vote is vote:
            self._cancel_vote(player)
        player.radio_vote_expired[vote.author_id] = self.now()
        await self._close_vote_message(vote, jukebox_ui.vote_expired(self._tr(player)))
        _changed(player)

    async def _expire_later(self, player: Any, nonce: str) -> None:
        await self.sleep(VOTE_TTL_S)
        async with player.radio_lock:
            vote = player.radio_vote
            if vote is None or vote.nonce != nonce:
                return
            if vote.epoch != player.radio_epoch or not self._passes(player, vote):
                await self._expire(player, vote)
                return
            finish = await self._pass(player)  # recalculado no prazo: quem saiu da call pode ter baixado o quórum
        if finish is not None:
            await finish()

    @staticmethod
    async def _close_vote_message(vote: RadioVote, text: str, *, mention_id: Optional[int] = None) -> None:
        if vote.message is None:
            return
        mentions = (
            disnake.AllowedMentions(users=[disnake.Object(mention_id)], roles=False, everyone=False)
            if mention_id is not None
            else disnake.AllowedMentions.none()
        )
        with suppress(Exception):
            await vote.message.edit(content=text, embed=None, components=[], allowed_mentions=mentions)

    # ------------------------------------------------------------------ queda (§2.4)

    def on_stream_lost(self, player: Any, mode: Optional[RadioMode] = None) -> None:
        """O fluxo caiu (fim, exceção ou travada do Lavalink em R, ou o player saiu do nó local): o recuo roda numa tarefa, sob o lock.

        ``mode`` = o modo que quem chama viu (rev. 3.3). A faixa sai do modo na hora: até a nova abertura o player não age sobre ele
        (``_pn_next_track`` não faz nada) e evento nenhum da faixa velha conta como queda."""
        current = player.radio_mode
        if current is None or (mode is not None and current is not mode):
            return
        current.track, current.on_air = None, False
        _changed(player)  # "reconectando" aparece já, mesmo com uma volta em curso (Alicerce N-s3)
        if current.retry_task is not None and not current.retry_task.done():
            return  # já há uma volta em curso (exceção e fim do mesmo fluxo)
        current.retry_task = self._spawn(self._recover(player, current, player.radio_epoch))

    async def _recover(self, player: Any, mode: RadioMode, epoch: int) -> None:
        relay = self.hub.relay
        async with player.radio_lock:
            if player.radio_mode is not mode or player.radio_epoch != epoch:
                return
            if mode.token is not None and relay.reached(mode.token) and not relay.limited(mode.token):
                mode.fault = True  # o relay recusar por política não é culpa da estação
            await self._revoke(mode)
        while True:
            retry = next_retry(mode.attempt, mode.on_air_since, self.now())
            mode.attempt = retry.attempt
            if retry.delay is None:
                await self._exhausted(player, mode, epoch)
                return
            mode.on_air_since = None
            mode.retry_at = self.wall() + retry.delay
            _changed(player)
            await self.sleep(retry.delay)
            if player.radio_mode is not mode or player.radio_epoch != epoch or player.is_closing:
                return
            reading = await self._reread(player, mode)
            async with player.radio_lock:
                if player.radio_mode is not mode or player.radio_epoch != epoch or player.is_closing:
                    return
                if not await self._reopen(player, mode, reading):
                    continue
                return

    async def resume_live(self, player: Any) -> None:
        """Retomar em R toca o ao vivo DE AGORA (A6): um fluxo novo pelo relay. Falhou: segue o recuo da queda (2, 4 e 8 s)."""
        async with player.radio_lock:
            mode = player.radio_mode
            if mode is None:
                return
            mode.track, mode.on_air = None, False
            _changed(player)
            await self._revoke(mode)
            epoch = player.radio_epoch
        reading = await self._reread(player, mode)
        async with player.radio_lock:
            if player.radio_mode is not mode or player.radio_epoch != epoch or player.is_closing:
                return
            if mode.track is not None:
                return  # outra volta abriu o fluxo durante a leitura
            if await self._reopen(player, mode, reading):
                retry = mode.retry_task
                if retry is not None and not retry.done() and retry is not asyncio.current_task():
                    retry.cancel()  # a volta pendente não abre um segundo fluxo depois desta (CodeRabbit, PR 270)
                    # o cancelamento só conclui quando o loop roda a tarefa: uma queda neste meio tempo armaria outra volta (Crivo S1)
                    mode.retry_task = None
                return
            epoch = player.radio_epoch
        if mode.retry_task is None or mode.retry_task.done():
            mode.retry_task = self._spawn(self._recover(player, mode, epoch))

    async def _reread(self, player: Any, mode: RadioMode) -> _Reading:
        """Premium de novo (Q4) e a estação relida (``fresh_for_play``), SEM o lock: diretório e DNS podem demorar."""
        try:
            if await self.hub.premium.fresh(player.guild.id) is None:
                return _Reading(premium=False)
            return _Reading(station=await self.hub.directory.fresh_for_play(mode.uuid))
        except Exception as error:  # noqa: BLE001 - quem trata é o ``_reopen``
            return _Reading(error=error)

    async def _reopen(self, player: Any, mode: RadioMode, reading: Optional[_Reading] = None) -> bool:
        """Uma nova tentativa (sob o lock) com o que o ``_reread`` leu: ficha nova do relay."""
        if reading is None:
            reading = await self._reread(player, mode)
        try:
            if not reading.premium:
                mode.attempt = len(LIVE_RETRY_S)  # sem premium a Jukebox para já, sem contar na saúde
                return False
            if reading.error is not None:
                raise reading.error
            station = reading.station
            if station is None:
                mode.fault = True
                return False
            await self._to_local(player)  # de volta ao nó LOCAL, sem reenviar nada (Minor 2)
            # nunca dois fluxos no mesmo modo: a ficha anterior, se ainda houver, cai antes da nova
            await self._revoke(mode)
            await self._open(player, mode, station)
            return True
        except StationFailure:
            mode.fault = True
            return False
        except Exception as error:  # noqa: BLE001 - diretório, Lavalink ou Discord: não é culpa da estação; só o tipo vai ao log
            logger.warning("Nova tentativa do modo rádio falhou (%s)", type(error).__name__)
            return False

    async def _exhausted(self, player: Any, mode: RadioMode, epoch: int) -> None:
        from empiremuse.utils.music import jukebox_ui

        async with player.radio_lock:
            if player.radio_mode is not mode or player.radio_epoch != epoch:
                return
            if mode.fault:
                with suppress(Exception):
                    await self.hub.health.record_exhausted(mode.uuid)  # Q5: uma vez, ao esgotar
            await self._to_idle(player, mode)
        channel = player.text_channel
        if channel is None:
            return
        member = player.guild.get_member(mode.starter_id)
        mention = getattr(member, "mention", f"<@{mode.starter_id}>")
        with suppress(Exception):
            await channel.send(
                jukebox_ui.dropped_text(self._tr(player), mode.name, mention),
                allowed_mentions=disnake.AllowedMentions(
                    users=[disnake.Object(mode.starter_id)], roles=False, everyone=False
                ),
            )
        logger.info("Modo rádio da Jukebox parou depois de %d tentativas", mode.attempt)

    # ------------------------------------------------------------------ estrela do player (§4.2)

    async def toggle_favorite(self, user_id: int, player: Any) -> Reply:
        """A estrela do player em R vai para as MINHAS favoritas ao vivo (o uuid vem do player, o nome é relido pelo diretório, s6)."""
        from empiremuse.utils.radio.custom_favorites import Toggled
        from empiremuse.utils.radio.favorites import FavoriteNotFound
        from empiremuse.utils.radio.premium import RadioUnavailable
        from empiremuse.utils.radio.user_favorites import USER_LIVE_FAVORITES_MAX

        mode = player.radio_mode
        if mode is None:
            return "radio.live.not_found", {}
        try:
            result = await self.hub.user_favorites.toggle_station(user_id, mode.uuid)
        except FavoriteNotFound:
            return "radio.live.not_found", {}
        except RadioUnavailable:
            return "radio.owner.unavailable", {}
        if result is Toggled.FULL:
            return "radio.favorites.mine.full", {"max": USER_LIVE_FAVORITES_MAX}
        station = stored_text(mode.name, 80)
        return ("radio.favorites.mine.added" if result is Toggled.ADDED else "radio.favorites.mine.removed"), {
            "station": station
        }
