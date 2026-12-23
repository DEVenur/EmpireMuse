"""A rádio ao vivo da Jukebox pelo serviço, sem ``Interaction`` (painel e Activity): ``radio_play`` e ``radio_leave``.

Quem decide é o ``JukeboxRadio``, a mesma porta dos botões e do ``/fav_manager``, sob o ``radio_lock``; aqui só se acha ou se traz o player e
a recusa dele vira um código.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Hashable
from typing import Any, Optional, Union

from empiremuse.player.bring import bring_player, join, join_voice
from empiremuse.player.call import Call, look, resolve_call, voice_channel, voice_guild
from empiremuse.player.next_state import state_of
from empiremuse.player.preparing import Preparing
from empiremuse.player.results import Actor, Done, Refused, Result, Voted
from empiremuse.rules.radio_mode import Decision
from empiremuse.utils.url_guard import UnsafeUrl, ensure_public_url, log_refusal

DIRECTORY_PREFIX = "rb:"  # estação "em alta" do diretório, como a prateleira a anuncia

VOTE_OPENED = "jukebox.radio.vote.opened"

# texto da recusa da rádio: (código, motivo)
CODES: dict[str, tuple[str, Optional[str]]] = {
    "player.you_must_join_a_voice_2": ("not_in_voice", None),
    "player.control.bot_unavailable": ("bot_unavailable", None),
    "jukebox.radio.other_call": ("other_call", None),
    "jukebox.radio.player_closed": ("no_player", None),
    "jukebox.radio.no_local_node": ("node_unavailable", None),
    "jukebox.radio.restricted": ("forbidden", "restricted"),
    "jukebox.radio.dj_only": ("forbidden", "not_dj"),
    "jukebox.radio.vote.not_eligible": ("forbidden", "not_eligible"),
    "jukebox.radio.vote.running": ("busy", "vote_running"),
    "jukebox.radio.vote.cooldown": ("cooldown", "vote"),
    "jukebox.radio.switch_wait": ("cooldown", "switch"),
    "radio.refused.no_premium": ("radio_unavailable", "no_premium"),
    "jukebox.radio.has_24h": ("radio_unavailable", "has_24h"),
    "radio.refused.station_down": ("radio_unavailable", "station_down"),
    "radio.live.not_found": ("radio_unavailable", "not_found"),
}


def radio_refusal(refused: Any) -> Refused:
    """A recusa do ``JukeboxRadio`` como código do serviço; uma sem código próprio (diretório ou banco fora) é ``unavailable``."""
    code, reason = CODES.get(refused.key, ("radio_unavailable", "unavailable"))
    fields: dict[str, Any] = {"reason": reason} if reason else {}
    if (wait := refused.fields.get("retry_after")) is not None:
        fields["retry_after"] = math.ceil(wait)
    return Refused(code, fields)


class RadioOps:
    """A parte de rádio do serviço (``PlayerControlService``)."""

    stream_guard: Callable[[str], Awaitable[None]] = staticmethod(ensure_public_url)

    pool: Any
    now: Callable[[], float]
    creating: Callable[[int], asyncio.Lock]
    preparing: Preparing
    _changed: Callable[[], None]

    async def _find_or_bring(
        self,
        actor: Actor,
        guild_id: int,
        request: Hashable,
        *,
        checked: bool = False,
        ready: Optional[Callable[[Any, Any], Awaitable[Any]]] = None,
    ) -> Union[Call, Refused]:
        """Com a vaga de criação: o player da call, que outro pedido pode ter trazido durante a espera, ou o que vai entrar nela."""
        found = resolve_call(self.pool, actor.user_id, guild_id, bot_id=actor.bot_id)
        if isinstance(found, Call):
            self.preparing.mark(found.player, request)
            return found
        return await bring_player(
            self.pool,
            actor,
            guild_id,
            checked=checked,
            now=self.now(),
            mark=lambda player, made=False: self.preparing.mark(player, request, made=made),
            ready=ready,
        )

    async def radio_play(self, actor: Actor, station: str) -> Result:
        """Toca a estação ao vivo (``<uuid>`` ou ``rb:<uuid>``; o resto é relido) na call de quem pediu, e traz o bot se ele não está lá."""
        from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused

        request, refused = object(), True
        try:
            uuid = station.removeprefix(DIRECTORY_PREFIX)
            result = await self._bring_and_play(actor, uuid, request, guarded=uuid != station)
            refused = isinstance(result, Refused)
        except RadioRefused as error:
            return radio_refusal(error)
        finally:
            await self.preparing.finish(request, refused=refused)
        return result

    async def radio_access(self, actor: Actor) -> tuple[str, Optional[str]]:
        """``(play, motivo)`` para a tela: ``yes``, ``vote`` ou ``no`` e o código, pelas mesmas portas do ``radio_play`` e sem efeito. A rádio
        não tem pedido ao DJ: com a aprovação ligada, quem não é DJ recebe ``no``/``not_dj``."""
        from empiremuse.utils.music.checks import has_radio_player, is_radio_only, pick_request_bot
        from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused

        guild_id = actor.guild_id if actor.guild_id is not None else voice_guild(self.pool, actor.user_id)
        call: Any = resolve_call(self.pool, actor.user_id, actor.guild_id)
        if isinstance(call, Call):
            place = look(call, actor.user_id)
            if isinstance(place, str):
                return "no", place
            guild_id, bot, channel_id, player = call.guild_id, call.bot, call.channel_id, call.player
            member = place.member
        else:
            if call not in ("no_player", "not_in_voice"):
                return "no", call
            if guild_id is None:
                return "no", "not_in_voice"
            seen = [b for b in self.pool.get_all_bots() if b.user and voice_channel(b, guild_id, actor.user_id)]
            if not seen:
                return "no", "not_in_voice"
            bot = pick_request_bot(self.pool, guild_id, seen[0].get_guild(guild_id).get_member(actor.user_id))
            voice = None if bot is None else voice_channel(bot, guild_id, actor.user_id)
            if voice is None or is_radio_only(bot) or has_radio_player(bot, guild_id):
                return "no", "no_free_bot"
            if not bot.gateway_up(guild_id):
                return "no", "bot_unavailable"
            member, channel_id = bot.get_guild(guild_id).get_member(actor.user_id), voice.id
            player = bot.music.players.get(guild_id)
        try:
            decision = await self.pool.radio.jukebox.live_access(member, bot, guild_id, channel_id, player)
        except RadioRefused as error:
            refused = radio_refusal(error)
            if refused.code == "cooldown":
                return "no", "vote_cooldown"
            return "no", refused.fields.get("reason") or refused.code
        return ("vote" if decision is Decision.VOTE else "yes"), None

    async def _bring_and_play(self, actor: Actor, station: str, request: Hashable, *, guarded: bool) -> Result:
        """Um player só nasce ou entra depois de a estação ser achada."""
        from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused
        from empiremuse.utils.radio.live_play import local_node

        jukebox = self.pool.radio.jukebox
        guild_id = actor.guild_id if actor.guild_id is not None else voice_guild(self.pool, actor.user_id)
        call: Any = resolve_call(self.pool, actor.user_id, actor.guild_id, bot_id=actor.bot_id)

        found = False

        async def find() -> None:
            nonlocal found
            entry = await jukebox.find_station(actor.user_id, station)
            if guarded:  # o endereço que o diretório deu, conferido antes de qualquer efeito (o relay confere de novo ao conectar)
                try:
                    await self.stream_guard(entry.url_resolved)
                except UnsafeUrl as error:
                    log_refusal(error)
                    raise RadioRefused("radio.live.not_found") from None
            found = True

        async def check(bot: Any, channel_id: int, player: Any = None) -> None:
            await jukebox.check_live(guild_id, channel_id, bot, station)
            guild = bot.get_guild(guild_id)
            if guild is None:
                raise RadioRefused("player.control.bot_unavailable")
            if (member := guild.get_member(actor.user_id)) is None:  # saiu do servidor durante a leitura
                raise RadioRefused("player.you_must_join_a_voice_2")
            await jukebox.check_dj(member, bot, guild_id, player)
            if not found:
                await find()

        async def ready(bot: Any, voice: Any) -> Any:
            await check(bot, voice.id)
            return local_node(bot)

        if not isinstance(call, Call):
            if guild_id is None or call not in ("no_player", "not_in_voice"):
                return Refused(call)
            async with self.creating(guild_id):
                call = await self._find_or_bring(actor, guild_id, request, ready=ready)
                if isinstance(call, Refused):
                    return call
                if not call.player.is_connected:
                    await check(call.bot, call.channel_id, call.player)
                    voice = call.bot.get_guild(guild_id).get_channel(call.channel_id)
                    await join(call.player, join_voice(call.player, voice), self.now())
        else:
            self.preparing.mark(call.player, request)
        place = look(call, actor.user_id)
        if isinstance(place, str):
            return Refused(place)
        await jukebox.check_live(call.guild_id, call.channel_id, call.bot, station)
        if guarded and not found:
            await find()
        key, fields = await jukebox.play_live(place.member, call.player, station)
        self._changed()
        if key == VOTE_OPENED:
            return self._radio_vote(call.player, "radio_play")
        track_id = getattr(call.player.current, "unique_id", None)
        return Done(track_id, call.player.queue.version, fields=dict(fields))

    async def radio_leave(self, actor: Actor) -> Result:
        """Para a rádio ao vivo e deixa o player ocioso: DJ na hora, os outros por votação."""
        call = resolve_call(self.pool, actor.user_id, actor.guild_id, bot_id=actor.bot_id)
        if isinstance(call, str):
            return Refused(call)
        place = look(call, actor.user_id)
        if isinstance(place, str):
            return Refused(place)
        if call.player.radio_mode is None:
            return Refused("unchanged", {"reason": "not_in_radio"})
        left = await self._leave_radio_by(self.pool.radio.jukebox.leave, call.player, place.member)
        if not isinstance(left, Refused):
            self._changed()
        return left or Done(getattr(call.player.current, "unique_id", None), call.player.queue.version)

    async def _leave_radio_by(self, leave: Callable[..., Awaitable[None]], player: Any, member: Any) -> Any:
        """Sai da rádio pela porta dela: ``None`` se saiu, a votação aberta ou a recusa."""
        from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused

        try:
            await leave(member, player)
        except RadioRefused as refused:
            return self._radio_vote(player, "radio_leave") if refused.key == VOTE_OPENED else radio_refusal(refused)
        return None

    def _radio_vote(self, player: Any, action: str) -> Voted:
        """A votação que acabou de abrir; quem pediu já é o primeiro voto. Se ela já acabou, a troca pode estar a caminho: ``pending``."""
        vote = self.pool.radio.jukebox.vote_view(player)
        if vote is None:
            return Voted(action, 1, 1, pending=True)
        return Voted(action, vote.votes, vote.needed, **state_of(player))
