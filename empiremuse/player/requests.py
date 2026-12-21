"""Pedidos que esperam a aprovação do DJ (``queue_approval`` do servidor): só na memória do player, com limite por pessoa e por player e com
prazo. O ``enqueue`` é quem cria um; aqui ele é listado, decidido, retirado e esquecido.

A pessoa que saiu da call não perde o pedido, mas ele some da lista e não pode ser aceito enquanto ela não volta.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Optional, Union

from empiremuse.player.authority import real_dj
from empiremuse.player.call import look, read_guild_data, read_standing, resolve_call
from empiremuse.player.next_state import state_after
from empiremuse.player.queue_ops import NOT_DJ, forget_history, refill
from empiremuse.player.queue_rules import arrange, queue_limit
from empiremuse.player.results import Actor, Done, Refused, Result
from empiremuse.rules.servers import approval_on
from empiremuse.utils.user_ban import user_bans_of

if TYPE_CHECKING:
    from empiremuse.player.control_lock import OnWait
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


@dataclass(eq=False)
class RequestBook:
    """Os pedidos de um player e o aviso deles no chat. ``changed`` acorda a tarefa que cuida dos dois."""

    items: tuple[Request, ...] = ()
    closed: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: Optional[asyncio.Task[None]] = None
    notice: Any = None  # a mensagem no chat do player, uma só
    notice_on: bool = False  # ela diz agora que há pedidos

    def replace(self, items: tuple[Request, ...]) -> None:
        self.items = items
        self.changed.set()

    def find(self, request_id: str) -> Optional[Request]:
        return next((request for request in self.items if request.id == request_id), None)

    def room_for(self, user_id: int) -> Optional[Refused]:
        """``None`` se a pessoa ainda pode pedir; senão, qual limite ela alcançou."""
        if sum(request.user_id == user_id for request in self.items) >= MAX_PER_PERSON:
            return Refused("queue_full", {"reason": "own_requests", "limit": MAX_PER_PERSON})
        if len(self.items) >= MAX_PER_PLAYER:
            return Refused("queue_full", {"reason": "requests", "limit": MAX_PER_PLAYER})
        return None


def _of(request: Request, user_id: int) -> bool:
    return request.user_id == user_id or any(track.requester == user_id for track in request.tracks)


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
    sleep: Callable[[float], Awaitable[Any]]
    _tasks: set[asyncio.Task]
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

    async def _ask_dj(self, ctx: Ctx, tracks: tuple[Any, ...], on_write: Optional[Callable[[], Any]] = None) -> Result:
        """Guarda o pedido, sem tocar na fila, na rádio nem na lista de DJs. O que já está na fila ou já espera não é pedido de novo."""
        player, book = ctx.player, ctx.player.requests

        queued = {track.unique_id for track in player.queue}
        waiting = {track.unique_id for request in book.items for track in request.tracks}
        fresh = tuple(track for track in tracks if track.unique_id not in queued)
        wanted = tuple(track for track in fresh if track.unique_id not in waiting)
        if fresh and not wanted:
            return Refused("unchanged", {"reason": "already_requested"})
        if wanted and (refused := book.room_for(ctx.actor.user_id)):
            return refused
        ctx.fields.update(placed="request" if wanted else "queue", added=0, skipped=len(fresh) - len(wanted), tracks=[])

        async def effect() -> None:
            if not wanted:
                return
            request = Request(secrets.token_urlsafe(12), ctx.actor.user_id, wanted, self.now() + REQUEST_TTL_S)
            ctx.fields["request"] = {"id": request.id, "expires_ms": REQUEST_TTL_S * 1000}
            ctx.fields["requested"] = request
            if on_write is not None:
                on_write()
            ctx.take_back = lambda: self._without(player, request.id)
            self._set_requests(player, (*book.items, request))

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
        player = ctx.player
        option = ctx.call.bot.config["QUEUE_MAX_ENTRIES"]
        owner = option > 0 and await ctx.call.bot.is_owner(ctx.place.member)
        limit = queue_limit(option, owner=owner)

        async def effect() -> Optional[Refused]:
            if self._live_request(ctx, request.id, True) is None or self._banned(request.user_id):
                return NOT_FOUND  # decidido, retirado, vencido ou apagado durante a última espera
            if player.radio_mode is not None:
                return Refused("radio_active", {"reason": "live"})
            queue, added = arrange(list(player.queue), request.tracks, None, limit, may_move=False)
            queued = {track.unique_id for track in player.queue}
            fresh = sum(track.unique_id not in queued for track in request.tracks)
            if fresh and not added:
                return Refused("queue_full", {"limit": limit})
            if added:
                forget_history(player, {track.unique_id for track in added})
                refill(player.queue, queue)
            self._without(player, request.id)
            ctx.fields.update(added=len(added), skipped=fresh - len(added), tracks=added)
            return None

        return await self._commit(ctx, None, effect)

    def _banned(self, user_id: int) -> bool:
        bans = user_bans_of(self.pool)
        return bans is not None and bans.is_blocked(user_id)

    async def requests_for_dj(self, actor: Actor) -> Union[Refused, tuple[Request, ...]]:
        """A lista de agora, só para o DJ de verdade, conferido aqui."""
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
        if not real_dj(read_standing(place.member, call.player, place.channel, guild_data)):
            return NOT_DJ
        now = self.now()
        return tuple(request for request in in_call(call.player, place.channel) if now < request.until)

    # ------------------------------------------------------------------ fim dos pedidos

    def _without(self, player: Any, request_id: str) -> None:
        self._set_requests(player, tuple(kept for kept in player.requests.items if kept.id != request_id))

    def close_requests(self, player: Any) -> None:
        """O player acabou: os pedidos somem com ele, e o aviso sai do chat."""
        book: RequestBook = player.requests
        book.closed = True
        if book.items or book.notice is not None:
            self._set_requests(player, ())

    def forget_requests(self, user_id: int) -> None:
        """O apagamento de dados ou o banimento da pessoa: somem os pedidos dela e os que levam músicas pedidas por ela (PT-33)."""
        for bot in self.pool.get_all_bots():
            for player in list(bot.music.players.values()):
                items = getattr(getattr(player, "requests", None), "items", ())
                kept = tuple(request for request in items if not _of(request, user_id))
                if len(kept) != len(items):
                    self._set_requests(player, kept)
                    self._changed()

    def _set_requests(self, player: Any, items: tuple[Request, ...]) -> None:
        book: RequestBook = player.requests
        book.replace(items)
        if book.task is None or book.task.done():
            book.task = asyncio.get_running_loop().create_task(self._tend(player))
            self._tasks.add(book.task)
            book.task.add_done_callback(self._tasks.discard)

    async def _tend(self, player: Any) -> None:
        """Enquanto há pedidos: tira os vencidos e mantém o aviso do chat igual ao que há. Uma tarefa por player."""
        from empiremuse.utils.music import request_ui

        book: RequestBook = player.requests
        while True:
            book.changed.clear()
            now = self.now()
            kept = tuple(request for request in book.items if now < request.until)
            if len(kept) != len(book.items):
                book.items = kept
                self._changed()
            await request_ui.sync_notice(player)
            if book.changed.is_set():
                continue
            if not book.items:
                return
            await self._until_change(book, min(request.until for request in book.items) - now)

    async def _until_change(self, book: RequestBook, seconds: float) -> None:
        waits = {asyncio.ensure_future(self.sleep(seconds)), asyncio.ensure_future(book.changed.wait())}
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
