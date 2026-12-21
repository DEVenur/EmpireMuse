"""``enqueue``: a única porta por onde uma pessoa põe música na fila (``/play``, canal da Jukebox, botões, ``/readd``, painel e Activity).

A decisão e a entrada na fila ficam dentro do ``control_lock``, sem espera entre conferir e enfileirar; a resposta e o começo da música
vêm depois dele, para um pedido não segurar o dos outros. "Tocar agora" termina a música atual, então fica inteiro dentro do lock.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Optional

from empiremuse.player import effects
from empiremuse.player.authority import control_power, real_dj
from empiremuse.player.bring import join_voice
from empiremuse.player.call import Call, resolve_call, voice_guild
from empiremuse.player.next_state import state_after
from empiremuse.player.queue_ops import NOT_DJ, refill, remember_undo
from empiremuse.player.queue_rules import arrange, queue_limit
from empiremuse.player.results import Actor, Done, Refused, Result, Voted

if TYPE_CHECKING:
    from empiremuse.player.control_lock import OnWait
    from empiremuse.player.service import Announce, Ctx

Connect = Callable[[Any], Awaitable[Any]]


@dataclass(frozen=True)
class Order:
    """O pedido: as músicas na ordem em que tocam e onde a pessoa quer que elas entrem. ``radio_epoch``: o do player quando o comando
    passou pela porta da rádio; uma rádio que começou depois descarta o pedido."""

    tracks: tuple[Any, ...]
    now: bool = False
    position: int = 0
    replace: bool = False
    leave_radio: bool = False
    radio_epoch: Optional[int] = None


def _forget_history(player: Any, ids: set[str]) -> None:
    """A música pedida de novo sai do histórico e das que falharam: ela está em um lugar só."""
    for items in (player.played, player.failed_tracks):
        if any(track.unique_id in ids for track in items):
            refill(items, [track for track in items if track.unique_id not in ids])


class EnqueueOps:
    """A parte de pedir música do serviço (``PlayerControlService``)."""

    pool: Any
    now: Callable[[], float]
    _creating: dict[int, asyncio.Lock]
    _guarded: Callable[..., Awaitable[Result]]
    _commit: Callable[..., Awaitable[Result]]
    _find_or_bring: Callable[..., Awaitable[Any]]
    _changed: Callable[[], None]
    _leave_radio_by: Callable[..., Awaitable[Any]]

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
        expected_queue: Optional[str] = None,
        connect: Optional[Connect] = None,
        announce: Announce = None,
        on_wait: OnWait = None,
    ) -> Result:
        """Põe ``tracks`` na fila. ``now``, ``position`` (1 = a próxima) e ``replace`` são do DJ de verdade: para os outros os dois
        primeiros viram o fim da fila (``placed: "queue"``) e o ``replace`` é recusado. Sem player na call, traz o bot. ``connect``: o
        comando já criou o player e conecta do jeito dele. ``announce`` recebe o ``Done`` com a música já na fila, antes de tocar."""
        if now and replace:
            raise ValueError("now e replace não vão juntos")
        order = Order(tuple(tracks), now, position, replace, leave_radio, radio_epoch)
        run = (actor, order, expected_queue, connect, announce, on_wait)
        guild_id = actor.guild_id if actor.guild_id is not None else voice_guild(self.pool, actor.user_id)
        result = await self._bring_and_add(guild_id, run)
        if isinstance(result, Refused) and guild_id is not None:
            await self._drop_idle(guild_id, actor)
        return result

    async def _bring_and_add(self, guild_id: Optional[int], run: tuple) -> Result:
        actor, connect = run[0], run[3]
        found = resolve_call(self.pool, actor.user_id, actor.guild_id, bot_id=actor.bot_id)
        if isinstance(found, Call):
            return await self._add(found, *run)
        if guild_id is None or found not in ("no_player", "not_in_voice"):
            return Refused(found)
        async with self.creating(guild_id):
            call = await self._find_or_bring(actor, guild_id, checked=connect is not None)
            return call if isinstance(call, Refused) else await self._add(call, *run)

    async def _drop_idle(self, guild_id: int, actor: Actor) -> None:
        """O player criado só para um pedido que não valeu: sem call, sem música e sem fila."""
        for bot in self.pool.get_all_bots():
            player = bot.music.players.get(guild_id) if bot.user else None
            if player is None or player.is_closing or player.is_connected or player.player_creator != actor.user_id:
                continue
            if getattr(player, "radio_id", None) is None and player.current is None and not player.queue:
                await player.destroy()

    async def _add(
        self,
        call: Call,
        actor: Actor,
        order: Order,
        expected_queue: Optional[str],
        connect: Optional[Connect],
        announce: Announce,
        on_wait: OnWait,
    ) -> Result:
        async def start(ctx: Ctx, now: bool) -> None:
            """Responde e toca. Uma resposta que falhou não deixa a música parada na fila."""
            player = ctx.player
            try:
                if announce is not None:
                    await announce(done(ctx))
            finally:
                if not player.is_connected:
                    player.joined_at = self.now()
                    await (connect(player) if connect is not None else join_voice(player, ctx.place.channel))
                if now:
                    await effects.play_next(player)
                    ctx.acted = True  # também se a resposta falhou
                elif player.current is None:
                    await player.process_next()
                    self._changed()  # fora do lock: a música que entrou na fila agora toca
                else:
                    player.update = True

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
            await start(accepted[0], False)
        elif not result.fields["added"] and announce is not None:
            await announce(result)
        after = done(accepted[0])
        return replace(result, track_id=after.track_id, queue_version=after.queue_version, pending=after.pending)

    async def _place(self, ctx: Ctx, order: Order, start: Callable[[Ctx, bool], Awaitable[None]]) -> Result:
        """Quem pode, onde a música entra e quanto cabe; tudo o que muda a fila é feito de uma vez, sem espera no meio."""
        player, dj = ctx.player, real_dj(ctx.standing)
        if order.replace and not dj:
            return NOT_DJ
        power = control_power(ctx.standing, call_has_dj=ctx.has_dj)
        if not power.allowed:
            return Refused("forbidden", {"reason": "restricted"})
        if player.radio_mode is not None and not order.leave_radio and order.radio_epoch is None:
            return Refused("radio_confirm_required")
        now = order.now and dj
        if (now or order.replace) and player.locked:
            return Refused("busy", {"reason": "loading"})
        ctx.spec = replace(ctx.spec, stage=now)
        option = ctx.call.bot.config["QUEUE_MAX_ENTRIES"]
        owner = option > 0 and await ctx.call.bot.is_owner(ctx.place.member)
        limit = queue_limit(option, owner=owner)
        index = 0 if now else order.position - 1 if dj and order.position > 0 else None

        def fresh() -> list[Any]:
            waiting = () if order.replace else {track.unique_id for track in player.queue}
            return [track for track in order.tracks if track.unique_id not in waiting]

        def full() -> bool:
            return not order.replace and len(player.queue) >= limit and bool(fresh())

        if full():
            return Refused("queue_full", {"limit": limit})

        async def effect() -> Optional[Refused]:
            if player.radio_mode is not None and order.leave_radio and (refused := await self._leave_live(ctx)):
                return refused
            if player.radio_mode is not None or order.radio_epoch not in (None, player.radio_epoch):
                return Refused("radio_active", {"reason": "discarded"})
            if full():  # outra porta encheu a fila enquanto este pedido era conferido
                return Refused("queue_full", {"limit": limit})
            before = [] if order.replace else list(player.queue)
            waiting = {track.unique_id for track in before}
            queue, tracks = arrange(before, order.tracks, index, limit, may_move=dj)
            taken = list(enumerate(player.queue)) if order.replace else []
            if tracks:
                _forget_history(player, {track.unique_id for track in tracks})
                refill(player.queue, queue)
            placed = "queue" if index is None else "now" if now else "position"
            asked = len(order.tracks) if dj else sum(t.unique_id not in waiting for t in order.tracks)
            ctx.fields.update(placed=placed, added=len(tracks), skipped=asked - len(tracks), tracks=tracks)
            if placed == "position" and tracks:
                ctx.fields["position"] = queue.index(tracks[0]) + 1
            if order.replace:
                ids = [track.unique_id for track in tracks]
                ctx.fields["undo"] = remember_undo(player, ctx.actor.user_id, self.now(), taken, added=ids)
            if now and tracks:
                await start(ctx, True)
            return None

        return await self._commit(ctx, None, effect, promote=power.would_promote and bool(fresh()))

    async def _leave_live(self, ctx: Ctx) -> Optional[Refused]:
        """A rádio ao vivo para pela porta dela: DJ na hora, os outros por votação (a música não entra enquanto ela não passa)."""
        left = await self._leave_radio_by(self.pool.radio.jukebox.leave_for_music, ctx.player, ctx.place.member)
        if isinstance(left, Voted):
            return Refused("radio_active", {"reason": "vote_opened", "votes": left.votes, "needed": left.needed})
        return left
