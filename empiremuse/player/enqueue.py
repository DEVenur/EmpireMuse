"""``enqueue``: a única porta por onde uma pessoa põe música na fila (``/play``, canal da Jukebox, botões, ``/readd``, painel e Activity).

A decisão e a entrada na fila ficam dentro do ``control_lock``, sem espera entre conferir e enfileirar; a resposta e o começo da música
vêm depois dele, para um pedido não segurar o dos outros. "Tocar agora" termina a música atual, então fica inteiro dentro do lock.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Hashable, MutableMapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Optional

from empiremuse.player import effects
from empiremuse.player.authority import control_power, real_dj
from empiremuse.player.bring import join, join_voice
from empiremuse.player.call import Call, bot_channel, look, resolve_call, voice_guild
from empiremuse.player.next_state import state_after
from empiremuse.player.preparing import Preparing
from empiremuse.player.queue_ops import (
    NOT_DJ,
    Gone,
    back_to_history,
    confirm_leaving,
    forget_history,
    refill,
    remember_undo,
    songs_limit,
)
from empiremuse.player.queue_rules import QUEUE_CAP_PER_PERSON, arrange, free_slots, owns
from empiremuse.player.refs import asked_again
from empiremuse.player.requests import Asking
from empiremuse.player.results import Actor, Done, Refused, Result, Voted
from empiremuse.rules.servers import approval_on

if TYPE_CHECKING:
    from empiremuse.player.control_lock import OnWait
    from empiremuse.player.service import Ctx

logger = logging.getLogger(__name__)

Connect = Callable[[Any], Awaitable[Any]]
Answer = Optional[Callable[[Any, Done], Awaitable[Any]]]


@dataclass(frozen=True)
class Order:
    """O pedido: as músicas na ordem em que tocam e onde a pessoa quer que elas entrem. ``leave_radio``: ela confirmou que a rádio pare.
    ``radio_epoch``: o do player quando ela pediu ou confirmou; uma rádio que começou depois descarta o pedido e continua. ``radio_player``:
    o player de que são as duas respostas; noutro que tomou o lugar dele elas não valem. ``on_write``: chamado
    com ``True`` logo antes de a fila ou os pedidos mudarem e com ``False`` se tudo o que entrou saiu
    sem tocar: nada do pedido ficou."""

    tracks: tuple[Any, ...]
    now: bool = False
    position: int = 0
    replace: bool = False
    leave_radio: bool = False
    radio_epoch: Optional[int] = None
    radio_player: Any = None
    on_write: Optional[Callable[[bool], Any]] = None
    asking: Optional[Asking] = None


class EnqueueOps:
    """A parte de pedir música do serviço (``PlayerControlService``)."""

    pool: Any
    now: Callable[[], float]
    _creating: MutableMapping[int, asyncio.Lock]
    preparing: Preparing
    _guarded: Callable[..., Awaitable[Result]]
    _commit: Callable[..., Awaitable[Result]]
    _find_or_bring: Callable[..., Awaitable[Any]]
    _changed: Callable[[], None]
    _leave_radio_by: Callable[..., Awaitable[Any]]
    _ask_dj: Callable[..., Awaitable[Result]]
    _asking: set[Asking]

    def creating(self, guild_id: int) -> asyncio.Lock:
        """A vaga de criar o player do servidor: um pedido por vez."""
        return self._creating.setdefault(guild_id, asyncio.Lock())

    async def enqueue(
        self,
        actor: Actor,
        tracks: Sequence[Any],
        *,
        now: bool = False,
        position: int = 0,
        replace: bool = False,
        leave_radio: bool = False,
        radio_epoch: Optional[int] = None,
        radio_player: Any = None,
        expected_queue: Optional[str] = None,
        connect: Optional[Connect] = None,
        request: Optional[Hashable] = None,
        announce: Answer = None,
        on_write: Optional[Callable[[bool], Any]] = None,
        on_wait: OnWait = None,
    ) -> Result:
        """Põe ``tracks`` na fila. Quem está na call do bot pode pedir, também no modo restrito; quem não é DJ de verdade tem até
        ``QUEUE_CAP_PER_PERSON`` músicas esperando (entra o que cabe e ``cap`` diz o teto). ``now``, ``position`` (1 = a próxima) e ``replace`` são do DJ de verdade: para os outros os dois
        primeiros viram o fim da fila (``placed: "queue"``) e o ``replace`` é recusado. Sem player na call, traz o bot. ``connect``: o
        comando já criou o player e conecta do jeito dele; ``request``: o ``request_of`` com que ele o marcou. ``announce`` recebe o player do pedido, que
        pode não ser o de quando o comando começou, e o ``Done`` com a música já na fila, antes de tocar. ``on_write`` é chamado com
        ``True`` logo antes de a fila mudar: até ali o pedido não deixou nada. Se o bot não consegue entrar na call, o que o pedido pôs sai,
        e ele é chamado com ``False`` se era tudo. Com ``queue_approval`` no servidor, o pedido de quem não é DJ de verdade espera o DJ
        (``placed: "request"``): nada entra na fila nem para a rádio."""
        if now and replace:
            raise ValueError("now e replace não vão juntos")
        request, refused = object() if request is None else request, True
        asking = Asking(frozenset({actor.user_id, *(track.requester for track in tracks)}))
        self._asking.add(asking)
        order = Order(tuple(tracks), now, position, replace, leave_radio, radio_epoch, radio_player, on_write, asking)
        run = (actor, order, expected_queue, connect, announce, on_wait)
        guild_id = actor.guild_id if actor.guild_id is not None else voice_guild(self.pool, actor.user_id)
        try:
            result = await self._bring_and_add(guild_id, request, run)
            refused = isinstance(result, Refused)
        finally:
            self._asking.discard(asking)
            await self.preparing.finish(request, refused=refused)
        return result

    async def may_enqueue(
        self,
        actor: Actor,
        tracks: Sequence[Any],
        *,
        now: bool = False,
        replace: bool = False,
        leave_radio: bool = False,
        expected_queue: Optional[str] = None,
    ) -> Optional[Refused]:
        """O que o ``enqueue`` já recusaria, sem mudar nem gastar nada: para quem ainda faz uma consulta demorada antes de pedir. O
        ``enqueue`` confere tudo de novo."""
        order = Order(tuple(tracks), now, 0, replace, leave_radio)
        found = resolve_call(self.pool, actor.user_id, actor.guild_id, bot_id=actor.bot_id)
        if isinstance(found, str):
            may_bring = found == "no_player" or (
                found == "not_in_voice" and actor.guild_id is None and voice_guild(self.pool, actor.user_id) is not None
            )
            return None if may_bring else Refused(found)

        async def body(ctx: Ctx) -> Optional[Refused]:
            if refused := self._may_ask(ctx, order):
                return refused
            if self._waits_for_dj(ctx):
                return self._capped(ctx, order)  # a rádio e a fila cheia não recusam um pedido que espera o DJ
            limit = await self._limit(ctx, order)
            return limit if isinstance(limit, Refused) else None

        return await self._guarded(actor, "enqueue", body, expected_queue=expected_queue, found=found)

    async def _bring_and_add(self, guild_id: Optional[int], request: Hashable, run: tuple) -> Result:
        actor, connect = run[0], run[3]
        found = resolve_call(self.pool, actor.user_id, actor.guild_id, bot_id=actor.bot_id)
        if isinstance(found, Call):
            self.preparing.mark(found.player, request)
            return await self._add(found, *run)
        if guild_id is None or found not in ("no_player", "not_in_voice"):
            return Refused(found)
        async with self.creating(guild_id):
            call = await self._find_or_bring(actor, guild_id, request, checked=connect is not None)
            return call if isinstance(call, Refused) else await self._add(call, *run)

    async def _add(
        self,
        call: Call,
        actor: Actor,
        order: Order,
        expected_queue: Optional[str],
        connect: Optional[Connect],
        announce: Answer,
        on_wait: OnWait,
    ) -> Result:
        async def start(ctx: Ctx, now: bool) -> Optional[Refused]:
            """Responde e toca. Uma resposta que falhou não deixa a música parada na fila."""
            refused, playing = None, getattr(ctx.player.current, "unique_id", None)
            try:
                if announce is not None:
                    await announce(ctx.player, done(ctx))
            finally:
                refused = await self._begin(ctx, playing, now, connect)
            return refused

        def done(ctx: Ctx) -> Done:
            return Done(fields=ctx.fields, **state_after(ctx))

        accepted: list[Ctx] = []

        async def body(ctx: Ctx) -> Result:
            accepted.append(ctx)
            return await self._place(ctx, order, start)

        result = await self._guarded(actor, "enqueue", body, expected_queue=expected_queue, on_wait=on_wait, found=call)
        if not isinstance(result, Done):
            return result
        if result.fields["placed"] == "request":
            return await self._wait_for_dj(accepted[0], result, connect, announce)
        if result.fields["placed"] != "now" and result.fields["added"]:
            if refused := await start(accepted[0], False):
                return refused
        elif not result.fields["added"] and announce is not None:
            await announce(accepted[0].player, result)
        after = done(accepted[0])
        return replace(result, track_id=after.track_id, queue_version=after.queue_version, pending=after.pending)

    async def _begin(
        self, ctx: Ctx, playing: Optional[str], now: bool, connect: Optional[Connect]
    ) -> Optional[Refused]:
        """Depois da resposta, com a música já na fila: entra na call e toca. ``now``: termina a música ``playing``, só se ela
        ainda toca, não está acabando sozinha e quem pediu continua na call; senão a pedida espera a vez dela, que é a próxima."""
        player, call = ctx.player, ctx.call
        if refused := await self._enter(ctx, connect, locked=now):
            return refused
        if player.current is None:
            await player.process_next()
            if not now:
                self._changed()  # fora do lock: a música que entrou na fila agora toca
        elif (
            now
            and player.current.unique_id == playing
            and not player.locked
            and not isinstance(look(call, ctx.actor.user_id), str)
        ):
            await effects.play_next(player)
        else:
            player.update = True
        ctx.acted = True  # também se a resposta falhou
        return None

    async def _enter(self, ctx: Ctx, connect: Optional[Connect], *, locked: bool = False) -> Optional[Refused]:
        """O ``_join``. Se ele não deu certo, avisa que o player mudou: o que o pedido pôs saiu, ou a música toca. Com o lock (``locked``)
        quem avisa é o ``_guarded``."""
        entered = False
        try:
            refused = await self._join(ctx, connect)
            entered = refused is None
            return refused
        finally:
            if not entered and not locked:
                self._changed()

    async def _join(self, ctx: Ctx, connect: Optional[Connect]) -> Optional[Refused]:
        """Entra na call, se o bot ainda não está nela. Se ele não entrou, o que o pedido pôs sai (``take_back``): nada espera por ele. O
        comando recebe o erro, que diz o motivo à pessoa; os outros, a recusa."""
        player, call = ctx.player, ctx.call
        if player.is_closing or call.bot.music.players.get(call.guild_id) is not player:
            return Refused("no_player")  # alguém parou o player durante a resposta
        if player.is_connected:
            return None
        entering = connect(player) if connect is not None else join_voice(player, ctx.place.channel)
        try:
            await join(player, entering, self.now())
        except BaseException as error:
            if bot_channel(call.bot, call.guild_id) is not None:
                # entrou e falhou depois, como ao virar orador no palco: a música toca
                if player.current is None and player.queue:
                    await player.process_next()
                raise
            if ctx.take_back is not None:
                ctx.take_back()
            if connect is not None or not isinstance(error, Exception):
                raise
            logger.error("O bot não entrou na call de quem pediu uma música (%s)", type(error).__name__)
            return Refused("bot_unavailable", {"reason": "join_failed"})
        return None

    async def _wait_for_dj(self, ctx: Ctx, result: Done, connect: Optional[Connect], announce: Answer) -> Result:
        """Responde e entra na call, onde o DJ decide. O bot que entrou sem nada para tocar tem o tempo ocioso dele, também se a resposta
        falhou."""
        player, refused = ctx.player, None
        try:
            if announce is not None:
                await announce(player, result)
        finally:
            try:
                refused = await self._enter(ctx, connect)
            finally:
                if player.is_connected:
                    await effects.rest_if_forgotten(player)
        return refused or result

    @staticmethod
    def _may_ask(ctx: Ctx, order: Order) -> Optional[Refused]:
        """Quem pode pedir assim; acerta em ``ctx.spec`` o que o ``_admit`` confere."""
        dj = real_dj(ctx.standing)
        if order.replace and not dj:
            return NOT_DJ
        now = order.now and dj
        if (now or order.replace) and ctx.player.locked:
            return Refused("busy", {"reason": "loading"})
        ctx.spec = replace(ctx.spec, stage=now)
        return None

    @staticmethod
    def _waits_for_dj(ctx: Ctx) -> bool:
        return approval_on(ctx.guild_data) and not real_dj(ctx.standing)

    @staticmethod
    def _room(ctx: Ctx) -> Optional[int]:
        """Quantas músicas a mais a pessoa pode ter esperando; ``None``: o DJ de verdade não tem teto."""
        if real_dj(ctx.standing):
            return None
        return free_slots(
            ctx.player.queue, ctx.player.requests.items, ctx.actor.user_id, looping=ctx.player.loop == "queue"
        )

    def _capped(self, ctx: Ctx, order: Order) -> Optional[Refused]:
        """A pessoa já tem o teto de músicas esperando e este pedido traz uma nova."""
        if self._room(ctx) == 0 and self._fresh(ctx.player, order):
            return Refused("queue_full", {"reason": "queue_cap", "limit": QUEUE_CAP_PER_PERSON})
        return None

    @staticmethod
    def _as_own(ctx: Ctx, order: Order) -> Order:
        """Para quem não é DJ de verdade, a música de outra pessoa que ela pede de novo (``/readd``, fila salva) passa a ser dela:
        conta no teto dela."""
        if real_dj(ctx.standing):
            return order
        user_id = ctx.actor.user_id
        return replace(order, tracks=tuple(t if owns(t, user_id) else asked_again(t, user_id) for t in order.tracks))

    async def _limit(self, ctx: Ctx, order: Order) -> int | Refused:
        """Até quantas músicas a fila vai para quem pede, ou por que este pedido não entra: a rádio e a fila cheia."""
        player = ctx.player
        if refused := self._capped(ctx, order):
            return refused
        if player.radio_mode is not None and not order.leave_radio and order.radio_epoch is None:
            return confirm_leaving(player)
        limit = await songs_limit(ctx)
        return Refused("queue_full", {"limit": limit}) if self._full(player, order, limit) else limit

    @staticmethod
    def _fresh(player: Any, order: Order) -> list[Any]:
        waiting = () if order.replace else {track.unique_id for track in player.queue}
        return [track for track in order.tracks if track.unique_id not in waiting]

    def _full(self, player: Any, order: Order, limit: int) -> bool:
        return not order.replace and len(player.queue) >= limit and bool(self._fresh(player, order))

    async def _place(
        self, ctx: Ctx, order: Order, start: Callable[[Ctx, bool], Awaitable[Optional[Refused]]]
    ) -> Result:
        """Quem pode, onde a música entra e quanto cabe; tudo o que muda a fila é feito de uma vez, sem espera no meio."""
        player, dj = ctx.player, real_dj(ctx.standing)
        if refused := self._may_ask(ctx, order):
            return refused
        order = self._as_own(ctx, order)
        if self._waits_for_dj(ctx):
            return await self._ask_dj(ctx, order)
        if order.radio_player is not None and order.radio_player is not player:
            # outro player no lugar do que perguntou: a rádio dele continua e descarta o pedido, mesmo com o ``radio_epoch`` igual
            order = replace(order, leave_radio=False, radio_epoch=player.radio_epoch)
        limit = await self._limit(ctx, order)
        if isinstance(limit, Refused):
            return limit
        power = control_power(ctx.standing, call_has_dj=ctx.has_dj)
        now = order.now and dj
        index = 0 if now else order.position - 1 if dj and order.position > 0 else None

        def too_late(epoch: Optional[int]) -> Optional[Refused]:
            """O que mudou enquanto a rádio parava ou o pedido era conferido."""
            if isinstance(place := look(ctx.call, ctx.actor.user_id), str):
                return Refused(place)
            if player.radio_mode is not None or epoch not in (None, player.radio_epoch):
                return Refused("radio_active", {"reason": "discarded"})
            if refused := self._capped(ctx, order):
                return refused
            return Refused("queue_full", {"limit": limit}) if self._full(player, order, limit) else None

        async def effect() -> Optional[Refused]:
            epoch, stopped = order.radio_epoch, False
            if order.leave_radio:
                if player.radio_mode is not None:
                    if refused := await self._leave_live(ctx, order.radio_epoch):
                        return refused
                    stopped = player.radio_mode is None
                    ctx.acted = stopped  # a rádio parou, mesmo se a música não puder mais entrar
                if player.radio_mode is None and player.station is None:
                    epoch = None  # a rádio que ela confirmou parou, agora ou sozinha: a mudança era essa
            if refused := too_late(epoch):
                if stopped:
                    await effects.rest(player)
                return refused
            before = [] if order.replace else list(player.queue)
            waiting = {track.unique_id for track in before}
            room = self._room(ctx)
            most = limit if room is None else min(limit, len(before) + room)
            queue, tracks = arrange(before, order.tracks, index, most, may_move=dj)
            taken = list(enumerate(player.queue)) if order.replace else []
            gone: Gone = []

            def take_back() -> None:
                """Só o que ainda é deste pedido: a fila pode ter mudado enquanto o bot entrava."""
                undo = player.queue_undo
                ours = order.replace and undo is not None and undo.id == ctx.fields["undo"]["id"]
                # sem volta, alguém desfez a troca (a fila de antes já voltou); a volta de outra troca, a fila é a dela. A de uma remoção
                # depois desta troca não impede a fila de antes de voltar: só o que essa remoção tirou fica fora
                swapped = ours or (order.replace and undo is not None and not undo.added)
                old = waiting | {track.unique_id for _, track in taken}
                asked, queued = {track.unique_id for track in tracks}, {track.unique_id for track in player.queue}
                mine = asked - (set() if swapped else old)
                left = queued & mine
                rest = [track for track in player.queue if track.unique_id not in mine]
                if swapped:
                    out = {track.unique_id for track in rest} | (
                        set() if ours or undo is None else {track.unique_id for _, track in undo.taken}
                    )
                    rest = [*(track for _, track in taken if track.unique_id not in out), *rest]
                refill(player.queue, rest)
                back_to_history(gone, left)
                if ours:
                    player.queue_undo = None
                # uma que já tocou, ou que outra ação tirou e pode devolver, ainda é efeito do pedido
                if order.on_write is not None and asked <= queued and swapped is order.replace:
                    order.on_write(False)

            if tracks:
                if order.on_write is not None:
                    order.on_write(True)
                ctx.take_back = take_back
                gone += forget_history(player, {track.unique_id for track in tracks})
                refill(player.queue, queue)
                player.drop_suggestion()  # o pedido vem antes; a próxima do autoplay é escolhida quando ele tocar
                ctx.acted = True  # também se o começo da música, logo abaixo, falhar
            placed = "queue" if index is None else "now" if now else "position"
            asked = len(order.tracks) if dj else sum(t.unique_id not in waiting for t in order.tracks)
            ctx.fields.update(placed=placed, added=len(tracks), skipped=asked - len(tracks), tracks=tracks)
            if len(tracks) == room and asked > len(tracks):
                ctx.fields["cap"] = QUEUE_CAP_PER_PERSON
            if placed == "position" and tracks:
                ctx.fields["position"] = queue.index(tracks[0]) + 1
            if order.replace:
                ids = [track.unique_id for track in tracks]
                ctx.fields["undo"] = remember_undo(player, ctx.actor.user_id, self.now(), taken, added=ids)
            return await start(ctx, True) if now and tracks else None

        return await self._commit(ctx, None, effect, promote=power.would_promote and bool(self._fresh(player, order)))

    async def _leave_live(self, ctx: Ctx, epoch: Optional[int]) -> Optional[Refused]:
        """A rádio ao vivo para pela porta dela: DJ na hora, os outros por votação (a música não entra enquanto ela não passa). Se já não é
        a que a pessoa confirmou (``epoch``), ela segue."""
        leave = partial(
            self.pool.radio.jukebox.leave_for_music, still_valid=lambda: epoch in (None, ctx.player.radio_epoch)
        )
        left = await self._leave_radio_by(leave, ctx.player, ctx.place.member)
        if isinstance(left, Voted):
            ctx.acted = True  # a votação abriu: quem ouve as mudanças a mostra já
            return Refused("radio_active", {"reason": "vote_opened", "votes": left.votes, "needed": left.needed})
        return left
