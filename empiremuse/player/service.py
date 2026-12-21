"""``PlayerControlService``: a única porta que decide e executa as ações do player para comando, botão, painel e Activity.

Recebe um ``Actor`` e valores; devolve ``Done``, ``Voted`` ou ``Refused`` (``results``). Tudo que protege a call mora aqui (tabela
I1b do contrato): a pessoa na call do bot que toca e o gateway dele de pé, uma ação por membro por vez, o ``control_lock`` (espera
``LOCK_WAIT_S``, depois ``busy``), as expectativas, a trava de palco, a espera do YouTube, o intervalo por membro e as regras de quem
pode (``authority``). Os cogs só escrevem as mensagens: ``announce`` é chamado com o resultado depois da decisão e antes do efeito.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

import disnake
from disnake.ext import commands

from empiremuse.player import effects
from empiremuse.player.authority import (
    Door,
    EndAction,
    Standing,
    control_power,
    end_door,
    may_name_dj,
    near_end,
    real_dj,
    seek_door,
)
from empiremuse.player.call import Call, call_has_dj, clock, others_in_queue, read_standing, resolve_call, still_in_call
from empiremuse.player.results import Actor, Done, Refused, Result, Voted
from empiremuse.player.votes import back_target, call_listeners, leave_repeat, nothing_before
from empiremuse.rules.skip_vote import SongVotes, cast, eligible_voters, recount, reopen, tally
from empiremuse.utils.db import DBModel

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

LOCK_WAIT_S = 2.0
BUCKETS = {"end": (4, 13), "pause": (2, 7), "seek": (2, 10), "loop": (3, 5), "autoplay": (2, 15)}
VOTE_ORDER = (EndAction.STOP, EndAction.SKIP, EndAction.BACK)

Announce = Optional[Callable[[Result], Awaitable[Any]]]
Effect = Callable[[], Awaitable[Any]]


@dataclass(frozen=True)
class Spec:
    """O que a operação precisa (tabela I1b): música tocando, trava de palco, espera do YouTube, ``player.locked`` e o intervalo."""

    needs_song: bool = True
    stage: bool = False
    youtube: bool = False
    locked: bool = False
    bucket: Optional[str] = None


SPECS = {
    "vote_skip": Spec(stage=True, locked=True),
    "skip": Spec(stage=True, youtube=True, locked=True, bucket="end"),
    "queue_jump": Spec(stage=True, youtube=True, locked=True, bucket="end"),
    "back": Spec(needs_song=False, stage=True, locked=True, bucket="end"),
    "pause": Spec(bucket="pause"),
    "resume": Spec(bucket="pause"),
    "seek": Spec(stage=True, locked=True, bucket="seek"),
    "loop": Spec(bucket="loop"),
    "autoplay": Spec(needs_song=False, bucket="autoplay"),
    "volume": Spec(),  # o intervalo do volume fica no cog (exceção da tabela I1b)
    "stop": Spec(needs_song=False),
    "name_dj": Spec(needs_song=False),
}
PASSED_TEXT = {
    EndAction.SKIP: "legacy.skip.vote_passed",
    EndAction.BACK: "legacy.skip.vote_passed_back",
    EndAction.STOP: "legacy.skip.vote_passed_stop",
}


@dataclass
class Ctx:
    call: Call
    actor: Actor
    spec: Spec
    standing: Standing
    has_dj: bool
    fields: dict[str, Any] = field(default_factory=dict)

    @property
    def player(self) -> Any:
        return self.call.player


def track_id_of(player: Any) -> Optional[str]:
    current = getattr(player, "current", None)
    return current.unique_id if current is not None else None


def youtube_wait(player: Any, bot: Any) -> int:
    """Segundos que faltam da espera depois de uma música do YouTube começar (0 sem espera)."""
    current, started = player.current, getattr(player, "start_time", None)
    if current is None or started is None or current.info.get("sourceName") != "youtube":
        return 0
    elapsed = (disnake.utils.utcnow() - started).total_seconds()
    limit = bot.config["YOUTUBE_TRACK_COOLDOWN"]
    return limit - int(elapsed) if elapsed < limit else 0


async def announce_then(announce: Announce, result: Result, effect: Optional[Effect]) -> None:
    """Responde e depois faz o efeito; uma resposta que falhou não segura o efeito já decidido."""
    try:
        if announce is not None:
            await announce(result)
    finally:
        if effect is not None:
            await effect()


class PlayerControlService:
    def __init__(self, pool: BotPool, *, now: Callable[[], float] = clock) -> None:
        self.pool = pool
        self.now = now
        self._in_flight: set[tuple[int, int]] = set()
        self._buckets: dict[tuple[str, int, int], commands.Cooldown] = {}

    # ------------------------------------------------------------------ portas

    async def _guarded(self, actor: Actor, op: str, body: Callable[[Ctx], Awaitable[Result]], **expect: Any) -> Result:
        found = resolve_call(self.pool, actor.user_id, actor.guild_id, now=self.now())
        if isinstance(found, str):
            return Refused(found)
        spec = SPECS[op]
        if spec.needs_song and found.player.current is None:
            return Refused("nothing_playing")
        key = (found.player.guild.id, actor.user_id)
        if key in self._in_flight:
            return Refused("busy", {"reason": "in_flight"})
        self._in_flight.add(key)
        try:
            lock = found.player.control_lock
            try:
                await asyncio.wait_for(lock.acquire(), LOCK_WAIT_S)
            except TimeoutError:
                return Refused("busy", {"reason": "lock"})
            try:
                return await self._inside(found, actor, spec, body, **expect)
            finally:
                try:
                    await self._settle_pending(found.player)
                finally:
                    lock.release()
        finally:
            self._in_flight.discard(key)

    async def _inside(
        self,
        call: Call,
        actor: Actor,
        spec: Spec,
        body: Callable[[Ctx], Awaitable[Result]],
        expected_track: Optional[str] = None,
        expected_queue: Optional[str] = None,
    ) -> Result:
        player = call.player
        if problem := still_in_call(call, actor.user_id, self.now()):
            return Refused(problem)
        if spec.needs_song and player.current is None:
            return Refused("nothing_playing")
        if expected_track is not None and track_id_of(player) != expected_track:
            return Refused("track_changed", {"track_id": track_id_of(player)})
        if expected_queue is not None and player.queue.version != expected_queue:
            return Refused("queue_changed", {"queue_version": player.queue.version})
        if spec.locked and player.locked:
            return Refused("busy", {"reason": "loading"})
        guild_data = await call.bot.get_data(player.guild.id, db_name=DBModel.guilds)
        standing = read_standing(call.member, player, call.channel, guild_data)
        return await body(Ctx(call, actor, spec, standing, call_has_dj(player, call.channel)))

    async def _admit(self, ctx: Ctx) -> Optional[Refused]:
        """Depois das regras de quem pode e antes do efeito: trava de palco, espera do YouTube e o intervalo (como hoje)."""
        from empiremuse.utils.music.checks import voice_status_lock_remaining

        spec, player = ctx.spec, ctx.player
        if spec.stage or spec.youtube:
            owner = await ctx.call.bot.is_owner(ctx.call.member)
            if spec.stage and not owner and (remaining := voice_status_lock_remaining(player)) > 0:
                return Refused("stage_locked", {"retry_after": remaining})
            if spec.youtube and not owner and (remaining := youtube_wait(player, ctx.call.bot)) > 0:
                return Refused("cooldown", {"reason": "youtube", "retry_after": remaining})
        if spec.bucket is not None:
            rate, per = BUCKETS[spec.bucket]
            key = (spec.bucket, player.guild.id, ctx.actor.user_id)
            bucket = self._buckets.setdefault(key, commands.Cooldown(rate, per))
            if retry := bucket.update_rate_limit(self.now()):
                return Refused("cooldown", {"retry_after": retry, "rate": rate, "per": per})
        return None

    def _done(self, ctx: Ctx, dj_granted: bool = False) -> Done:
        return Done(track_id_of(ctx.player), ctx.player.queue.version, dj_granted, dict(ctx.fields))

    async def _commit(self, ctx: Ctx, announce: Announce, effect: Optional[Effect], *, promote: bool = False) -> Result:
        """A ação foi aceita: só agora quem agiu numa call sem DJ entra em ``player.dj`` (ler nunca promove)."""
        if refused := await self._admit(ctx):
            return refused
        if promote:
            ctx.player.dj.add(ctx.actor.user_id)
        done = self._done(ctx, dj_granted=promote)
        await announce_then(announce, done, effect)
        return done

    async def _dj_rule(self, ctx: Ctx, announce: Announce, effect: Optional[Effect]) -> Result:
        power = control_power(ctx.standing, call_has_dj=ctx.has_dj)
        if not power.allowed:
            return Refused("forbidden", {"reason": "restricted"})
        return await self._commit(ctx, announce, effect, promote=power.would_promote)

    async def _end_or_vote(self, ctx: Ctx, action: EndAction, door: Door, announce: Announce, ui: Any) -> Result:
        if door is Door.FORBID:
            return Refused("forbidden", {"reason": "not_dj"})
        if door is Door.VOTE:
            if refused := await self._admit(ctx):
                return refused
            return await self._vote(ctx, action, announce)
        return await self._commit(ctx, announce, lambda: effects.end_current(ctx.player, action, ui))

    # ------------------------------------------------------------------ votação

    async def _vote(self, ctx: Ctx, action: EndAction, announce: Announce) -> Result:
        player = ctx.player
        listeners = call_listeners(player)
        if listeners is None:
            return Refused("bot_unavailable")
        track_id = track_id_of(player) or ""
        result = cast(player.votes, track_id, action, ctx.actor.user_id, eligible_voters(listeners))
        player.votes = result.votes
        if result.over:
            return Refused("already_voted", {"reason": "closed"})
        if not result.allowed:
            return Refused("forbidden", {"reason": "not_eligible"})
        if result.repeated and not result.passed:
            return Refused("already_voted")
        voted = Voted(action.value, result.given, result.needed, result.passed)
        if result.passed and action is EndAction.SKIP:
            leave_repeat(player, track_id)  # já decidido: se a música acabar durante a resposta, ela não volta
        await announce_then(announce, voted, (lambda: self._after_pass(player, track_id)) if result.passed else None)
        return voted

    async def _after_pass(self, player: Any, track_id: str) -> None:
        """A votação passou: refaz a conta com quem está na call agora e faz a ação, se a música votada ainda é a atual."""
        if player.votes.track_id == track_id:
            player.votes = reopen(player.votes)
        await self._settle_locked(player)

    async def _settle_locked(self, player: Any) -> None:
        if not player.votes.ballots:
            return
        listeners = call_listeners(player)
        if listeners is None:
            return
        track_id = player.votes.track_id if player.current is None else player.current.unique_id
        eligible = eligible_voters(listeners)
        player.votes = recount(player.votes, track_id, eligible)
        if player.current is None or player.locked:
            return  # a música está terminando ou o player se recupera: os votos ficam para a próxima conta
        for action in VOTE_ORDER:
            if tally(player.votes, action, eligible).passed:
                await self._finish_vote(player, action, track_id)
                return

    async def _finish_vote(self, player: Any, action: EndAction, track_id: str) -> None:
        if action is EndAction.SKIP and not leave_repeat(player, track_id):
            return
        if action is EndAction.BACK and nothing_before(player):
            return
        player.votes = SongVotes()
        player.set_command_log(emoji="⏭️", text=player.tr(PASSED_TEXT[action]))
        await effects.end_current(player, action)

    async def settle(self, player: Any) -> None:
        """Entrar, sair, ensurdecer ou uma música começar mudam quem vota: refaz a conta e faz a ação que passou. Com uma ação em
        curso, quem segura o ``control_lock`` refaz a conta antes de soltá-lo."""
        lock = player.control_lock
        if lock.locked():
            player.settle_pending = True
            return
        try:
            await asyncio.wait_for(lock.acquire(), LOCK_WAIT_S)
        except TimeoutError:
            player.settle_pending = True
            return
        try:
            player.settle_pending = False
            await self._settle_locked(player)
        finally:
            lock.release()

    async def _settle_pending(self, player: Any) -> None:
        if getattr(player, "settle_pending", False):
            player.settle_pending = False
            await self._settle_locked(player)

    # ------------------------------------------------------------------ operações

    async def vote_skip(
        self, actor: Actor, *, expected_track: Optional[str] = None, announce: Announce = None
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            if refused := await self._admit(ctx):
                return refused
            return await self._vote(ctx, EndAction.SKIP, announce)

        return await self._guarded(actor, "vote_skip", body, expected_track=expected_track)

    async def skip(
        self, actor: Actor, *, expected_track: Optional[str] = None, announce: Announce = None, ui: Any = None
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            door = end_door(EndAction.SKIP, ctx.standing, others_in_queue=False)
            return await self._end_or_vote(ctx, EndAction.SKIP, door, announce, ui)

        return await self._guarded(actor, "skip", body, expected_track=expected_track)

    async def queue_jump(
        self,
        actor: Actor,
        track_id: str,
        *,
        play_only: bool = False,
        expected_track: Optional[str] = None,
        expected_queue: Optional[str] = None,
        announce: Announce = None,
        ui: Any = None,
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            if not real_dj(ctx.standing):
                return Refused("forbidden", {"reason": "not_dj"})
            found = effects.find_in_queue(ctx.player, track_id)
            if found is None:
                return Refused("queue_changed", {"queue_version": ctx.player.queue.version})
            ctx.fields["track"] = found[0]
            return await self._commit(ctx, announce, lambda: effects.jump(ctx.player, found, play_only, ui))

        return await self._guarded(
            actor, "queue_jump", body, expected_track=expected_track, expected_queue=expected_queue
        )

    async def back(
        self,
        actor: Actor,
        *,
        leave_radio: bool = False,
        expected_track: Optional[str] = None,
        announce: Announce = None,
        ui: Any = None,
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            player = ctx.player
            radio = getattr(player, "radio_mode", None) is not None
            if nothing_before(player) and (radio or player.current is None):
                return Refused("nothing_playing", {"reason": "no_previous"})  # no ao vivo não há música anterior
            if radio and not leave_radio:
                return Refused("radio_confirm_required")
            if nothing_before(player):
                ctx.fields["restart"] = True  # recomeçar não termina a música: regra de DJ
                return await self._dj_rule(ctx, announce, lambda: effects.restart(player))
            ctx.fields["track"] = back_target(player)
            door = end_door(EndAction.BACK, ctx.standing, others_in_queue=False)
            return await self._end_or_vote(ctx, EndAction.BACK, door, announce, ui)

        return await self._guarded(actor, "back", body, expected_track=expected_track)

    async def stop(
        self, actor: Actor, *, expected_track: Optional[str] = None, announce: Announce = None, ui: Any = None
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            player = ctx.player
            if player.current is None and not player.queue:
                return await self._dj_rule(ctx, announce, lambda: effects.end_current(player, EndAction.STOP, ui))
            alone = not others_in_queue(player, ctx.actor.user_id)  # lido de novo dentro do lock
            door = end_door(EndAction.STOP, ctx.standing, others_in_queue=not alone)
            return await self._end_or_vote(ctx, EndAction.STOP, door, announce, ui)

        return await self._guarded(actor, "stop", body, expected_track=expected_track)

    async def seek(
        self, actor: Actor, position_ms: int, *, expected_track: Optional[str] = None, announce: Announce = None
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            player, current = ctx.player, ctx.player.current
            if current.is_stream:
                return Refused("not_seekable")
            position = max(0, position_ms)
            ending = position > player.position and near_end(position, current.duration)
            door = seek_door(ctx.standing, near_end=ending, call_has_dj=ctx.has_dj)
            ctx.fields.update(position_ms=position, forward=position > player.position)
            if door is Door.FORBID:
                return Refused("forbidden", {"reason": "restricted"})
            if door is Door.VOTE:
                if refused := await self._admit(ctx):
                    return refused
                return await self._vote(ctx, EndAction.SKIP, announce)
            own = real_dj(ctx.standing) or ctx.standing.requester
            promote = not own and control_power(ctx.standing, call_has_dj=ctx.has_dj).would_promote
            return await self._commit(ctx, announce, lambda: effects.seek_to(player, position), promote=promote)

        return await self._guarded(actor, "seek", body, expected_track=expected_track)

    async def pause(self, actor: Actor, *, announce: Announce = None) -> Result:
        return await self._set_pause(actor, "pause", True, announce)

    async def resume(self, actor: Actor, *, announce: Announce = None) -> Result:
        return await self._set_pause(actor, "resume", False, announce)

    async def _set_pause(self, actor: Actor, op: str, pause: bool, announce: Announce) -> Result:
        async def effect(player: Any) -> None:
            await player.set_pause(pause)
            if not pause and getattr(player, "radio_mode", None) is not None:
                await self.pool.radio.jukebox.resume_live(player)  # ao retomar, toca o ao vivo de agora

        async def body(ctx: Ctx) -> Result:
            if bool(ctx.player.paused) is pause:
                return Refused("unchanged", {"reason": "already_paused" if pause else "not_paused"})
            return await self._dj_rule(ctx, announce, lambda: effect(ctx.player))

        return await self._guarded(actor, op, body)

    async def volume(self, actor: Actor, value: int, *, announce: Announce = None) -> Result:
        async def body(ctx: Ctx) -> Result:
            if not 4 < value < 151:
                return Refused("out_of_range")
            return await self._dj_rule(ctx, announce, lambda: ctx.player.set_volume(value))

        return await self._guarded(actor, "volume", body)

    async def loop(self, actor: Actor, mode: str, *, announce: Announce = None) -> Result:
        async def body(ctx: Ctx) -> Result:
            player = ctx.player
            if getattr(player, "radio_mode", None) is not None:
                return Refused("radio_active")  # o ao vivo não tem fim
            if mode == player.loop:
                return Refused("unchanged", {"reason": "loop_active"})
            return await self._dj_rule(ctx, announce, lambda: self._set_loop(player, mode))

        return await self._guarded(actor, "loop", body)

    @staticmethod
    async def _set_loop(player: Any, mode: str) -> None:
        if mode in ("off", "current"):
            player.current.info["extra"]["track_loops"] = 0
        player.loop = False if mode == "off" else mode

    async def autoplay(self, actor: Actor, *, announce: Announce = None) -> Result:
        """Liga ou desliga o autoplay (só estar na call, sem a regra de DJ); com a estação da Jukebox ligada, desliga a estação."""

        async def body(ctx: Ctx) -> Result:
            if refused := await self._admit(ctx):
                return refused
            player = ctx.player
            jukebox = getattr(getattr(self.pool, "radio", None), "jukebox", None)
            station = await jukebox.end_station(player) if jukebox and player.station is not None else None
            if station is None:
                player.autoplay = not player.autoplay
            ctx.fields.update(station=station, autoplay=player.autoplay)
            done = self._done(ctx)
            await announce_then(announce, done, None if player.current else player.process_next)
            return done

        return await self._guarded(actor, "autoplay", body)

    async def name_dj(self, actor: Actor, user_id: int, *, add: bool, announce: Announce = None) -> Result:
        """``/add_dj`` põe ``user_id`` em ``named_dj``; ``/remove_dj`` tira das duas listas (a nomeada e a automática). Só quem
        ``may_name_dj``. Tirar quem começou o player pede gerenciar servidor, como hoje."""

        async def body(ctx: Ctx) -> Result:
            player = ctx.player
            if not may_name_dj(ctx.standing):
                return Refused("forbidden", {"reason": "not_dj"})
            if add:
                if user_id in player.named_dj:
                    return Refused("unchanged", {"reason": "already_named"})
                return await self._commit(ctx, announce, lambda: self._set_named(player, user_id, True))
            creator = user_id == player.player_creator
            if creator and not ctx.call.member.guild_permissions.manage_guild:
                return Refused("forbidden", {"reason": "creator"})
            if not creator and user_id not in player.named_dj and user_id not in player.dj:
                return Refused("unchanged", {"reason": "not_named"})
            ctx.fields["creator"] = creator
            return await self._commit(ctx, announce, lambda: self._set_named(player, user_id, False))

        return await self._guarded(actor, "name_dj", body)

    @staticmethod
    async def _set_named(player: Any, user_id: int, add: bool) -> None:
        if add:
            player.named_dj.add(user_id)
            return
        player.named_dj.discard(user_id)
        player.dj.discard(user_id)
        if user_id == player.player_creator:
            player.player_creator = None
