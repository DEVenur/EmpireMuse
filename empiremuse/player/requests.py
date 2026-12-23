"""Pedidos que esperam a aprovação do DJ (``queue_approval`` do servidor): só na memória do player, com limite por pessoa e por player e com
prazo. O ``enqueue`` é quem cria um; aqui ele é listado, decidido, retirado e esquecido.

A pessoa que saiu da call não perde o pedido, mas ele some da lista e não pode ser aceito enquanto ela não volta.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Container, Hashable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Optional, Union

from empiremuse.player.authority import real_dj
from empiremuse.player.call import look, read_guild_data, read_standing, resolve_call
from empiremuse.player.next_state import state_after
from empiremuse.player.queue_ops import NOT_DJ, back_to_history, forget_history, refill, songs_limit
from empiremuse.player.queue_rules import QUEUE_CAP_PER_PERSON, arrange, free_slots
from empiremuse.player.results import Actor, Done, Refused, Result
from empiremuse.rules.servers import approval_on
from empiremuse.utils.user_ban import user_bans_of

if TYPE_CHECKING:
    from empiremuse.player.control_lock import OnWait
    from empiremuse.player.enqueue import Order
    from empiremuse.player.service import Ctx

MAX_PER_PLAYER = 20
MAX_PER_PERSON = 3
REQUEST_TTL_S = 10 * 60
NOT_FOUND = Refused("not_found")  # não existe, venceu, já foi decidido ou não é de quem pergunta: a mesma resposta

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Request:
    """O que uma pessoa pediu de uma vez: uma música ou uma lista inteira."""

    id: str
    user_id: int
    tracks: tuple[Any, ...]
    until: float
    expires_ms: int  # o mesmo prazo no relógio de parede, para a tela

    def of(self, user_id: int) -> bool:
        """Foi feito pela pessoa ou leva uma música dela."""
        return self.user_id == user_id or any(track.requester == user_id for track in self.tracks)


@dataclass(eq=False)
class Asking:
    """Um ``enqueue`` em curso. ``forgotten``: os dados de alguém dele foram apagados (ou a pessoa, banida) nesse meio."""

    users: frozenset[int]
    forgotten: bool = False


def _song(track: Any) -> Hashable:
    """Qual música é: o ``unique_id`` é novo a cada busca."""
    source, identifier = track.info.get("sourceName"), getattr(track, "identifier", None)
    return (source, identifier) if source and identifier else track.uri


def plan(
    items: tuple[Request, ...], user_id: int, tracks: tuple[Any, ...], present: Container[int], limit: int, room: int
) -> Union[Refused, tuple[tuple[Request, ...], tuple[Any, ...]]]:
    """Os pedidos que ficam e as músicas de ``tracks`` que entram num novo de ``user_id``. O que a própria pessoa já pediu não conta de novo;
    o dos outros não é dito a ela. ``limit``: quantas músicas os pedidos do player guardam juntos. ``room``: quantas a
    pessoa ainda pode ter esperando (``queue_rules.free_slots``). Sem vaga, sai primeiro o pedido
    mais antigo de quem não está na call (``present``)."""
    mine = [request for request in items if request.user_id == user_id]
    asked = {_song(track) for request in mine for track in request.tracks}
    wanted = tuple(track for track in tracks if _song(track) not in asked)
    if not wanted:
        return Refused("unchanged", {"reason": "already_requested"})
    if len(mine) >= MAX_PER_PERSON:
        return Refused("queue_full", {"reason": "own_requests", "limit": MAX_PER_PERSON})
    if room <= 0:
        return Refused("queue_full", {"reason": "queue_cap", "limit": QUEUE_CAP_PER_PERSON})
    wanted = wanted[:room]
    while len(items) >= MAX_PER_PLAYER or _songs(items) >= limit:
        away = next((request for request in items if request.user_id not in present), None)
        if away is None:
            many = len(items) >= MAX_PER_PLAYER
            return Refused("queue_full", {"reason": "requests", "limit": MAX_PER_PLAYER} if many else {"limit": limit})
        items = tuple(request for request in items if request is not away)
    return items, wanted[: limit - _songs(items)]


def _songs(items: tuple[Request, ...]) -> int:
    return sum(len(request.tracks) for request in items)


@dataclass(eq=False)
class RequestBook:
    """Os pedidos de um player e as mensagens deles no chat. ``changed`` acorda a tarefa que cuida de tudo."""

    items: tuple[Request, ...] = ()
    closed: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: Optional[asyncio.Task[None]] = None
    notice: Any = None  # o aviso no chat do player, um só, enquanto há pedidos
    next_notice: float = float("-inf")  # antes disto não sai outro aviso
    answers: dict[str, Any] = field(default_factory=dict)  # pedido -> a resposta dele que sai do chat quando ele acaba
    failed_deletes: int = 0  # tentativas seguidas de apagar o que sobrou no chat
    next_delete: float = float("-inf")

    def find(self, request_id: str) -> Optional[Request]:
        return next((request for request in self.items if request.id == request_id), None)


def in_call(player: Any, channel: Any) -> tuple[Request, ...]:
    """Os pedidos de quem está na call agora."""
    return tuple(request for request in player.requests.items if request.user_id in channel.voice_states)


def visible_to(player: Any, channel: Any, user_id: int, *, dj: bool) -> tuple[Request, ...]:
    """O DJ de verdade vê todos; os outros, só os próprios (PT-07)."""
    return tuple(request for request in in_call(player, channel) if dj or request.user_id == user_id)


class RequestOps:
    """A parte dos pedidos do serviço (``PlayerControlService``)."""

    pool: Any
    now: Callable[[], float]
    wall: Callable[[], float]
    sleep: Callable[[float], Awaitable[Any]]
    _tasks: set[asyncio.Task]
    _closed: bool
    _asking: set[Asking]
    _guarded: Callable[..., Awaitable[Result]]
    _commit: Callable[..., Awaitable[Result]]
    _begin: Callable[..., Awaitable[Optional[Refused]]]
    _changed: Callable[[], None]

    async def needs_approval(self, player: Any, member: Any) -> bool:
        """A música desta pessoa esperaria o DJ? Só para as portas não perguntarem o que não vai acontecer; quem decide é o ``enqueue``."""
        try:
            guild_data = await read_guild_data(player.bot, player.guild_id)
        except TimeoutError:
            return False
        channel = getattr(getattr(member, "voice", None), "channel", None)
        return approval_on(guild_data) and not real_dj(read_standing(member, player, channel, guild_data))

    async def _ask_dj(self, ctx: Ctx, order: Order) -> Result:
        """Guarda o pedido, sem tocar na fila, na rádio nem na lista de DJs. O que já toca ou já está na fila não é pedido de novo."""
        player, book, user_id = ctx.player, ctx.player.requests, ctx.actor.user_id
        placed = {track.unique_id for track in (player.current, *player.queue) if track is not None}
        fresh = tuple(track for track in order.tracks if track.unique_id not in placed)
        limit = await songs_limit(ctx)

        def planned() -> Any:
            room = free_slots(player.queue, book.items, user_id, looping=player.loop == "queue")
            return plan(book.items, user_id, fresh, ctx.place.channel.voice_states, limit, room)

        if fresh and isinstance(refused := planned(), Refused):
            return refused
        ctx.fields.update(placed="queue", added=0, skipped=0, tracks=[])

        async def effect() -> Optional[Refused]:
            if not fresh:
                return None
            if order.asking is not None and order.asking.forgotten:
                return NOT_FOUND
            if isinstance(room := planned(), Refused):  # de novo: a lista pode ter mudado nas esperas
                return room
            kept, wanted = room
            slots = free_slots(player.queue, book.items, user_id, looping=player.loop == "queue")
            if len(wanted) == slots and len(fresh) > slots:
                ctx.fields["cap"] = QUEUE_CAP_PER_PERSON
            ends = int((self.wall() + REQUEST_TTL_S) * 1000)
            request = Request(secrets.token_urlsafe(12), user_id, wanted, self.now() + REQUEST_TTL_S, ends)
            ctx.fields.update(
                placed="request",
                skipped=len(fresh) - len(wanted),
                request={"id": request.id, "expires_ms": REQUEST_TTL_S * 1000},
                requested=request,
            )

            def take_back() -> None:
                # se o pedido já não espera, alguém decidiu, e as músicas podem estar na fila
                waits = player.requests.find(request.id) is not None
                self._without(player, request.id)
                if waits and order.on_write is not None:
                    order.on_write(False)

            if order.on_write is not None:
                order.on_write(True)
            ctx.take_back = take_back
            self._set_requests(player, (*kept, request))
            return None

        return await self._commit(ctx, None, effect)

    async def request_decide(self, actor: Actor, request_id: str, approve: bool, *, on_wait: OnWait = None) -> Result:
        """O DJ de verdade aceita ou recusa; quem pediu só retira o próprio. O pedido é procurado só no player da call de quem decide."""
        accepted: list[Ctx] = []

        async def body(ctx: Ctx) -> Result:
            dj = real_dj(ctx.standing)
            if approve and not dj:
                return NOT_DJ
            request = self._live_request(ctx, request_id, dj)
            if request is None:
                return NOT_FOUND
            ctx.fields["requested"] = request
            if not approve:
                return await self._commit(ctx, None, lambda: self._drop(ctx, request_id, dj))
            result = await self._approve(ctx, request)
            accepted.append(ctx)
            return result

        result = await self._guarded(actor, "request_decide", body, on_wait=on_wait)
        if not accepted or not isinstance(result, Done) or not result.fields["added"]:
            return result
        # fora do lock, como no ``enqueue``: se não tocava nada, começa
        if refused := await self._begin(accepted[0], None, False, None):
            return refused
        return replace(result, **state_after(accepted[0]))

    def _live_request(self, ctx: Ctx, request_id: str, dj: bool) -> Optional[Request]:
        """O pedido, se ele ainda vale agora e quem pergunta pode vê-lo."""
        request = ctx.player.requests.find(request_id)
        if request is None or self.now() >= request.until:
            return None
        mine = request.user_id == ctx.actor.user_id
        return request if mine or (dj and request in in_call(ctx.player, ctx.place.channel)) else None

    async def _drop(self, ctx: Ctx, request_id: str, dj: bool) -> Optional[Refused]:
        if self._live_request(ctx, request_id, dj) is None:
            return NOT_FOUND
        self._without(ctx.player, request_id)
        return None

    async def _approve(self, ctx: Ctx, request: Request) -> Result:
        """Põe o pedido no fim da fila, com quem pediu como dono. O que já entrou por outro caminho não muda de lugar. Sem vaga, ou com
        uma rádio ao vivo no ar, ele continua esperando."""
        player, limit = ctx.player, await songs_limit(ctx)

        async def effect() -> Optional[Refused]:
            if self._live_request(ctx, request.id, True) is None or self._banned(request.user_id):
                return NOT_FOUND  # decidido, retirado, vencido ou apagado durante a última espera
            if player.radio_mode is not None:
                return Refused("radio_active", {"reason": "live"})
            # a mesma faixa pode ter voltado a tocar enquanto esperava (``/readd`` e voltar): ela nunca fica em dois lugares
            playing = getattr(player.current, "unique_id", None)
            tracks = [track for track in request.tracks if track.unique_id != playing]
            queue, added = arrange(list(player.queue), tracks, None, limit, may_move=False)
            queued = {track.unique_id for track in player.queue}
            fresh = sum(track.unique_id not in queued for track in tracks)
            if fresh and not added:
                return Refused("queue_full", {"limit": limit})
            if added:
                mine = {track.unique_id for track in added}
                gone = forget_history(player, mine)
                refill(player.queue, queue)

                def take_back() -> None:
                    """O bot saiu da call e não conseguiu voltar: a fila não fica à espera dele, e a pessoa pede de novo."""
                    left = {track.unique_id for track in player.queue} & mine
                    refill(player.queue, [track for track in player.queue if track.unique_id not in mine])
                    back_to_history(gone, left)

                ctx.take_back = take_back
            self._without(player, request.id)
            ctx.fields.update(added=len(added), skipped=fresh - len(added), tracks=added)
            return None

        return await self._commit(ctx, None, effect)

    def _banned(self, user_id: int) -> bool:
        bans = user_bans_of(self.pool)
        return bans is not None and bans.is_blocked(user_id)

    async def _seen_by(self, actor: Actor) -> Union[Refused, tuple[bool, tuple[Request, ...]]]:
        """Se a pessoa é o DJ de verdade agora, e os pedidos que ela pode ver."""
        call = resolve_call(self.pool, actor.user_id, actor.guild_id, bot_id=actor.bot_id)
        if isinstance(call, str):
            return Refused(call)
        try:
            guild_data = await read_guild_data(call.bot, call.guild_id)
        except TimeoutError:
            return Refused("bot_unavailable")
        place = look(call, actor.user_id)
        if isinstance(place, str):
            return Refused(place)
        dj, now = real_dj(read_standing(place.member, call.player, place.channel, guild_data)), self.now()
        seen = visible_to(call.player, place.channel, actor.user_id, dj=dj)
        return dj, tuple(request for request in seen if now < request.until)

    async def requests_for_dj(self, actor: Actor) -> Union[Refused, tuple[Request, ...]]:
        """A lista de agora, só para o DJ de verdade, conferido aqui."""
        seen = await self._seen_by(actor)
        if isinstance(seen, Refused):
            return seen
        return seen[1] if seen[0] else NOT_DJ

    async def requested_track(self, actor: Actor, track_id: str) -> Any:
        """A música que a tela mostra num pedido que a pessoa pode ver (a primeira dele). ``None``: qualquer outra coisa."""
        seen = await self._seen_by(actor)
        shown = () if isinstance(seen, Refused) else (request.tracks[0] for request in seen[1])
        return next((track for track in shown if track.unique_id == track_id), None)

    # ------------------------------------------------------------------ fim dos pedidos

    def _without(self, player: Any, request_id: str) -> None:
        self._set_requests(player, tuple(kept for kept in player.requests.items if kept.id != request_id))

    def close_requests(self, player: Any) -> None:
        """O player acabou: os pedidos somem com ele, e o aviso sai do chat."""
        book: RequestBook = player.requests
        book.closed = True
        if book.items or book.notice is not None or book.answers:
            self._set_requests(player, ())

    def tie_answer(self, player: Any, request_id: str, message: Any) -> None:
        """A mensagem que respondeu ao pedido sai do chat quando ele acaba, por qualquer motivo."""
        player.requests.answers[request_id] = message
        self._wake(player)

    def forget_requests(self, user_id: int) -> None:
        """O apagamento de dados ou o banimento da pessoa: somem os pedidos dela e os que levam músicas pedidas por ela (PT-33), também o
        que ainda está sendo feito."""
        for asking in self._asking:
            asking.forgotten = asking.forgotten or user_id in asking.users
        for bot in self.pool.get_all_bots():
            for player in list(bot.music.players.values()):
                items = getattr(getattr(player, "requests", None), "items", ())
                kept = tuple(request for request in items if not request.of(user_id))
                if len(kept) != len(items):
                    self._set_requests(player, kept)
                    self._changed()

    def _set_requests(self, player: Any, items: tuple[Request, ...]) -> None:
        player.requests.items = items
        self._wake(player)

    def _wake(self, player: Any) -> None:
        book: RequestBook = player.requests
        book.changed.set()
        # no encerramento só o player que fecha ainda tem o que fazer: tirar as mensagens dele do chat
        if (book.task is None or book.task.done()) and (book.closed or not self._closed):
            book.task = asyncio.get_running_loop().create_task(self._tend(player))
            self._tasks.add(book.task)
            book.task.add_done_callback(self._tasks.discard)

    async def _tend(self, player: Any) -> None:
        """Enquanto há pedidos, ou mensagens deles que não saíram do chat: tira os vencidos e mantém o chat igual ao que há. Uma tarefa por
        player. As esperas contam do começo da rodada: o que o Discord demorou a responder já passou."""
        from empiremuse.utils.music import request_ui

        book: RequestBook = player.requests
        while True:
            book.changed.clear()
            now = self.now()
            kept = tuple(request for request in book.items if now < request.until)
            if len(kept) != len(book.items):
                book.items = kept
                self._changed()
            waits = [await request_ui.clear_messages(book, now), await request_ui.sync_notice(player, now)]
            if book.changed.is_set():
                continue
            ends = [now + wait for wait in waits if wait is not None] + [request.until for request in book.items]
            if not ends:
                return
            if (left := min(ends) - self.now()) > 0:
                await self._until_change(book, left)

    async def _until_change(self, book: RequestBook, seconds: float) -> None:
        waits = {asyncio.ensure_future(self.sleep(seconds)), asyncio.ensure_future(book.changed.wait())}
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
