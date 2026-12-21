"""``enqueue``: a única porta por onde uma pessoa põe música na fila (``/play``, canal da Jukebox, botões, ``/readd``, painel e Activity).

A decisão e a entrada na fila ficam dentro do ``control_lock``, sem espera entre conferir e enfileirar; a resposta e o começo da música
vêm depois dele, para um pedido não segurar o dos outros. "Tocar agora" termina a música atual, então fica inteiro dentro do lock.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Hashable, MutableMapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Optional

from empiremuse.player import effects
from empiremuse.player.authority import control_power, real_dj
from empiremuse.player.bring import join, join_voice
from empiremuse.player.call import Call, bot_channel, look, resolve_call, voice_guild
from empiremuse.player.next_state import state_after
from empiremuse.player.preparing import PREPARING_S, Preparing
from empiremuse.player.queue_ops import NOT_DJ, confirm_leaving, refill, remember_undo
from empiremuse.player.queue_rules import arrange, queue_limit
from empiremuse.player.results import Actor, Done, Refused, Result, Voted

if TYPE_CHECKING:
    from empiremuse.player.control_lock import OnWait
    from empiremuse.player.service import Ctx

logger = logging.getLogger(__name__)

Connect = Callable[[Any], Awaitable[Any]]
Answer = Optional[Callable[[Any, Done], Awaitable[Any]]]
Gone = list[tuple[Any, int, Any]]  # o que saiu do histórico: a lista, o lugar e a música


@dataclass(frozen=True)
class Order:
    """O pedido: as músicas na ordem em que tocam e onde a pessoa quer que elas entrem. ``radio_epoch``: o do player quando o comando
    passou pela porta da rádio; uma rádio que começou depois descarta o pedido. ``admitted``: o ``admit`` já gastou o intervalo dele.
    ``on_write``: chamado com ``True`` logo antes de a fila mudar e com ``False`` se as músicas saíram todas dela sem
    tocar: nada do pedido ficou."""

    tracks: tuple[Any, ...]
    now: bool = False
    position: int = 0
    replace: bool = False
    leave_radio: bool = False
    radio_epoch: Optional[int] = None
    admitted: bool = False
    on_write: Optional[Callable[[bool], Any]] = None


def _forget_history(player: Any, ids: set[str]) -> Gone:
    """A música pedida de novo sai do histórico e das que falharam: ela está em um lugar só. Devolve o que saiu, para o
    ``_back_to_history``."""
    gone: Gone = []
    for items in (player.played, player.failed_tracks):
        found = [(items, position, track) for position, track in enumerate(items) if track.unique_id in ids]
        if found:
            refill(items, [track for track in items if track.unique_id not in ids])
            gone += found
    return gone


def _back_to_history(gone: Gone, ids: set[str]) -> None:
    """As músicas ``ids`` voltam ao lugar em que estavam, contado sem as que não voltam."""
    for items, position, track in gone:
        if track.unique_id in ids:
            lost = sum(old is items and at < position and other.unique_id not in ids for old, at, other in gone)
            tracks = list(items)
            tracks.insert(position - lost, track)
            refill(items, tracks)


class EnqueueOps:
    """A parte de pedir música do serviço (``PlayerControlService``)."""

    pool: Any
    now: Callable[[], float]
    _creating: MutableMapping[int, asyncio.Lock]
    preparing: Preparing
    _admitted: dict[Hashable, float]
    _admit: Callable[..., Awaitable[Optional[Refused]]]
    _guarded: Callable[..., Awaitable[Result]]
    _commit: Callable[..., Awaitable[Result]]
    _find_or_bring: Callable[..., Awaitable[Any]]
    _changed: Callable[[], None]
    _leave_radio_by: Callable[..., Awaitable[Any]]

    def creating(self, guild_id: int) -> asyncio.Lock:
        """A vaga de criar o player do servidor: um pedido por vez."""
        return self._creating.setdefault(guild_id, asyncio.Lock())

    async def admit(self, actor: Actor, request: Hashable, *, now: bool = False) -> Optional[Refused]:
        """O pedido de um comando, antes de a rádio parar por ele: as regras de quem pode e o intervalo, gasto aqui. O ``enqueue`` com o
        mesmo ``request`` não o gasta de novo, então um pedido recusado nunca deixa a call sem a rádio e sem a música."""

        async def body(ctx: Ctx) -> Optional[Refused]:
            if refused := self._may_ask(ctx, Order((), now)) or await self._admit(ctx):
                return refused
            at = self.now()
            kept = {who: until for who, until in self._admitted.items() if until > at}
            self._admitted = kept | {request: at + PREPARING_S}
            return None

        return await self._guarded(actor, "enqueue", body)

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
        expected_queue: Optional[str] = None,
        connect: Optional[Connect] = None,
        request: Optional[Hashable] = None,
        announce: Answer = None,
        on_write: Optional[Callable[[bool], Any]] = None,
        on_wait: OnWait = None,
    ) -> Result:
        """Põe ``tracks`` na fila. ``now``, ``position`` (1 = a próxima) e ``replace`` são do DJ de verdade: para os outros os dois
        primeiros viram o fim da fila (``placed: "queue"``) e o ``replace`` é recusado. Sem player na call, traz o bot. ``connect``: o
        comando já criou o player e conecta do jeito dele; ``request``: o ``request_of`` com que ele o marcou. ``announce`` recebe o player do pedido, que
        pode não ser o de quando o comando começou, e o ``Done`` com a música já na fila, antes de tocar. ``on_write`` é chamado
        com ``True`` logo antes de a fila mudar: até ali o pedido não deixou nada. Se o bot não consegue entrar na call, as músicas do pedido saem
        da fila, e ele é chamado com ``False`` se eram todas."""
        if now and replace:
            raise ValueError("now e replace não vão juntos")
        request, refused = object() if request is None else request, True
        admitted = self._admitted.pop(request, 0.0) > self.now()
        order = Order(tuple(tracks), now, position, replace, leave_radio, radio_epoch, admitted, on_write)
        run = (actor, order, expected_queue, connect, announce, on_wait)
        guild_id = actor.guild_id if actor.guild_id is not None else voice_guild(self.pool, actor.user_id)
        try:
            result = await self._bring_and_add(guild_id, request, run)
            refused = isinstance(result, Refused)
        finally:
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
        if player.is_closing or call.bot.music.players.get(call.guild_id) is not player:
            return Refused("no_player")  # alguém parou o player durante a resposta
        if not player.is_connected:
            entered = False
            try:
                if refused := await self._enter(ctx, connect):
                    return refused
                entered = True
            finally:
                if not entered and not now:
                    self._changed()  # fora do lock: a fila voltou ao que era, ou a música toca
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

    async def _enter(self, ctx: Ctx, connect: Optional[Connect]) -> Optional[Refused]:
        """Entra na call. Se o bot não entrou, as músicas do pedido saem da fila: nada espera por ele. O comando recebe o erro, que diz o
        motivo à pessoa; os outros, a recusa."""
        player, call = ctx.player, ctx.call
        entering = connect(player) if connect is not None else join_voice(player, ctx.place.channel)
        try:
            await join(player, entering, self.now())
        except BaseException as error:
            if bot_channel(call.bot, call.guild_id) is not None:
                # entrou e falhou depois, como ao virar orador no palco: a música toca
                if player.current is None:
                    await player.process_next()
                raise
            if ctx.take_back is not None:
                ctx.take_back()
            if connect is not None or not isinstance(error, Exception):
                raise
            logger.error("O bot não entrou na call de quem pediu uma música (%s)", type(error).__name__)
            return Refused("bot_unavailable", {"reason": "join_failed"})
        return None

    @staticmethod
    def _may_ask(ctx: Ctx, order: Order) -> Optional[Refused]:
        """Quem pode pedir assim; acerta em ``ctx.spec`` o que o ``_admit`` confere e gasta."""
        dj = real_dj(ctx.standing)
        if order.replace and not dj:
            return NOT_DJ
        if not control_power(ctx.standing, call_has_dj=ctx.has_dj).allowed:
            return Refused("forbidden", {"reason": "restricted"})
        now = order.now and dj
        if (now or order.replace) and ctx.player.locked:
            return Refused("busy", {"reason": "loading"})
        ctx.spec = replace(ctx.spec, stage=now, bucket=None if order.admitted else ctx.spec.bucket)
        return None

    async def _limit(self, ctx: Ctx, order: Order) -> int | Refused:
        """Até quantas músicas a fila vai para quem pede, ou por que este pedido não entra: quem pode, a rádio e a fila cheia."""
        player = ctx.player
        if refused := self._may_ask(ctx, order):
            return refused
        if player.radio_mode is not None and not order.leave_radio and order.radio_epoch is None:
            return confirm_leaving(player)
        option = ctx.call.bot.config["QUEUE_MAX_ENTRIES"]
        limit = queue_limit(option, owner=option > 0 and await ctx.call.bot.is_owner(ctx.place.member))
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
        limit = await self._limit(ctx, order)
        if isinstance(limit, Refused):
            return limit
        power = control_power(ctx.standing, call_has_dj=ctx.has_dj)
        now = order.now and dj
        index = 0 if now else order.position - 1 if dj and order.position > 0 else None

        def too_late() -> Optional[Refused]:
            """O que mudou enquanto a rádio parava ou o pedido era conferido."""
            if isinstance(place := look(ctx.call, ctx.actor.user_id), str):
                return Refused(place)
            if player.radio_mode is not None or order.radio_epoch not in (None, player.radio_epoch):
                return Refused("radio_active", {"reason": "discarded"})
            return Refused("queue_full", {"limit": limit}) if self._full(player, order, limit) else None

        async def effect() -> Optional[Refused]:
            leaving = player.radio_mode is not None and order.leave_radio
            if leaving:
                if refused := await self._leave_live(ctx):
                    return refused
                ctx.acted = True  # a rádio parou, mesmo se a música não puder mais entrar
            if refused := too_late():
                if leaving:
                    await effects.rest(player)
                return refused
            before = [] if order.replace else list(player.queue)
            waiting = {track.unique_id for track in before}
            queue, tracks = arrange(before, order.tracks, index, limit, may_move=dj)
            taken = list(enumerate(player.queue)) if order.replace else []
            gone: Gone = []

            def take_back() -> None:
                """Só o que ainda é deste pedido: a fila pode ter mudado enquanto o bot entrava."""
                undo = player.queue_undo
                swapped = order.replace and undo is not None and undo.id == ctx.fields["undo"]["id"]
                old = waiting | {track.unique_id for _, track in taken}
                asked, queued = {track.unique_id for track in tracks}, {track.unique_id for track in player.queue}
                mine = asked - (set() if swapped else old)
                left = queued & mine
                rest = [track for track in player.queue if track.unique_id not in mine]
                refill(player.queue, [*(track for _, track in taken), *rest] if swapped else rest)
                _back_to_history(gone, left)
                if swapped:
                    player.queue_undo = None
                # uma que já tocou, ou que outra ação tirou e pode devolver, ainda é efeito do pedido
                if order.on_write is not None and asked <= queued and swapped is order.replace:
                    order.on_write(False)

            if tracks:
                if order.on_write is not None:
                    order.on_write(True)
                ctx.take_back = take_back
                gone += _forget_history(player, {track.unique_id for track in tracks})
                refill(player.queue, queue)
                ctx.acted = True  # também se o começo da música, logo abaixo, falhar
            placed = "queue" if index is None else "now" if now else "position"
            asked = len(order.tracks) if dj else sum(t.unique_id not in waiting for t in order.tracks)
            ctx.fields.update(placed=placed, added=len(tracks), skipped=asked - len(tracks), tracks=tracks)
            if placed == "position" and tracks:
                ctx.fields["position"] = queue.index(tracks[0]) + 1
            if order.replace:
                ids = [track.unique_id for track in tracks]
                ctx.fields["undo"] = remember_undo(player, ctx.actor.user_id, self.now(), taken, added=ids)
            return await start(ctx, True) if now and tracks else None

        return await self._commit(ctx, None, effect, promote=power.would_promote and bool(self._fresh(player, order)))

    async def _leave_live(self, ctx: Ctx) -> Optional[Refused]:
        """A rádio ao vivo para pela porta dela: DJ na hora, os outros por votação (a música não entra enquanto ela não passa)."""
        left = await self._leave_radio_by(self.pool.radio.jukebox.leave_for_music, ctx.player, ctx.place.member)
        if isinstance(left, Voted):
            ctx.acted = True  # a votação abriu: quem ouve as mudanças a mostra já
            return Refused("radio_active", {"reason": "vote_opened", "votes": left.votes, "needed": left.needed})
        return left
