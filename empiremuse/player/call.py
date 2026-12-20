"""Achar a call de quem controla o player e conferir que a pessoa ainda está nela (núcleo 2, PT-02, PT-04, PT-05).

Membro, canal e estado de voz vêm sempre do cache do bot que toca, nunca de outro bot nem do cliente. Com o gateway desse bot fora
(ou mudo por mais de ``GATEWAY_SILENCE_S``) o cache pode estar velho: nada é lido como estado e toda ação é recusada.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, NamedTuple, Optional, Union

from empiremuse.player.authority import Standing

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore, BotPool

GATEWAY_SILENCE_S = 50.0  # o heartbeat é de uns 41 s: 50 s sem nada recebido é conexão morta em silêncio


class Sighting(NamedTuple):
    """Um bot que vê a pessoa na call em que ele toca."""

    bot_id: int
    guild_id: int
    channel_id: int


AMBIGUOUS = Sighting(0, 0, 0)


def choose_call(sightings: list[Sighting]) -> Optional[Sighting]:
    """A call da pessoa. Dois players na mesma call: o primeiro bot (a ordem é a do ``identifier``). Duas calls diferentes (caches
    que discordam, ou voz em outro servidor): ``AMBIGUOUS``."""
    if not sightings:
        return None
    calls = {(sighting.guild_id, sighting.channel_id) for sighting in sightings}
    return sightings[0] if len(calls) == 1 else AMBIGUOUS


def gateway_alive(up: bool, seen_at: float, now: float) -> bool:
    return up and now - seen_at <= GATEWAY_SILENCE_S


def clock() -> float:
    return time.perf_counter()


def last_receive(bot: Any) -> float:
    """Quando o gateway do bot recebeu algo pela última vez (o mesmo relógio de ``clock``)."""
    keep_alive = getattr(getattr(bot, "ws", None), "_keep_alive", None)
    received = getattr(keep_alive, "_last_recv", None)
    return received if isinstance(received, float) else getattr(bot, "gateway_seen_at", 0.0)


def bot_alive(bot: Any, now: float) -> bool:
    return gateway_alive(getattr(bot, "gateway_up", False), last_receive(bot), now)


class Call(NamedTuple):
    bot: BotCore
    player: Any
    member: Any
    channel: Any


def bot_channel(player: Any) -> Any:
    return getattr(getattr(getattr(getattr(player, "guild", None), "me", None), "voice", None), "channel", None)


def _sightings(pool: BotPool, user_id: int, guild_id: Optional[int]) -> tuple[list[Sighting], dict[Sighting, Call]]:
    sightings: list[Sighting] = []
    found: dict[Sighting, Call] = {}
    for bot in sorted(pool.get_all_bots(), key=lambda b: b.identifier):
        if not bot.user:
            continue
        players = [bot.music.players.get(guild_id)] if guild_id is not None else list(bot.music.players.values())
        for player in players:
            channel = bot_channel(player)
            if player is None or channel is None or getattr(player, "radio_id", None) is not None:
                continue  # o player da rádio 24 h não é controlado por aqui
            if user_id not in channel.voice_states:
                continue
            member = player.guild.get_member(user_id)
            if member is None:
                continue
            sighting = Sighting(bot.user.id, player.guild.id, channel.id)
            sightings.append(sighting)
            found[sighting] = Call(bot, player, member, channel)
    return sightings, found


def _in_voice(pool: BotPool, user_id: int, guild_id: Optional[int]) -> bool:
    for bot in pool.get_all_bots():
        guild = bot.get_guild(guild_id) if guild_id is not None else None
        member = guild.get_member(user_id) if guild is not None else None
        if member is not None and getattr(member, "voice", None) is not None:
            return True
    return False


def resolve_call(pool: BotPool, user_id: int, guild_id: Optional[int] = None, *, now: float) -> Union[Call, str]:
    """O player da call em que ``user_id`` está, ou o código da recusa. Os comandos passam o servidor; sem ele (painel) decide a
    voz vista pelos gateways, e duas calls diferentes são ``ambiguous_call``."""
    sightings, found = _sightings(pool, user_id, guild_id)
    chosen = choose_call(sightings)
    if chosen == AMBIGUOUS:
        return "ambiguous_call"
    if chosen is None:
        return "no_player" if _in_voice(pool, user_id, guild_id) else "not_in_voice"
    call = found[chosen]
    if not bot_alive(call.bot, now):
        return "bot_unavailable"
    return call


def still_in_call(call: Call, user_id: int, now: float) -> Optional[str]:
    """``None`` se a pessoa ainda está na call do player e o bot ainda a vê; senão, o código. Conferido dentro do lock, antes de
    cada efeito."""
    if not bot_alive(call.bot, now):
        return "bot_unavailable"
    player = call.player
    if getattr(player, "is_closing", False) or call.bot.music.players.get(player.guild.id) is not player:
        return "no_player"
    channel = bot_channel(player)
    if channel is None or channel.id != call.channel.id:
        return "no_player"
    if user_id not in channel.voice_states:
        return "other_call"
    return None


def _has_dj_role(member: Any, guild_data: Optional[dict]) -> bool:
    roles = {getattr(role, "id", None) for role in getattr(member, "roles", ())}
    return any(str(role).isdecimal() and int(role) in roles for role in (guild_data or {}).get("djroles") or ())


def read_standing(member: Any, player: Any, channel: Any, guild_data: Optional[dict]) -> Standing:
    """O ``Standing`` do membro, lido sem efeito colateral."""
    perms = getattr(member, "guild_permissions", None)
    current = getattr(player, "current", None)
    return Standing(
        staff=bool(perms and (perms.administrator or perms.manage_guild or perms.manage_channels)),
        move_members=bool(channel is not None and channel.permissions_for(member).move_members),
        dj_role=_has_dj_role(member, guild_data),
        named=member.id in getattr(player, "named_dj", ()),
        creator=member.id == getattr(player, "player_creator", None),
        auto_dj=member.id in getattr(player, "dj", ()),
        requester=current is not None and getattr(current, "requester", None) == member.id,
        restricted=bool(getattr(player, "restrict_mode", False)),
    )


def call_has_dj(player: Any, channel: Any) -> bool:
    """Alguém na call tem poder de DJ (então ninguém é promovido): como hoje, mais os nomeados."""
    for member in getattr(channel, "members", ()):
        if member.bot:
            continue
        if member.id in player.dj or member.id in player.named_dj or member.id == player.player_creator:
            return True
        if channel.permissions_for(member).move_members:
            return True
    return False


def others_in_queue(player: Any, user_id: int) -> bool:
    """A fila tem música pedida por outra pessoa? Autoplay e estação (o bot é quem pede) não são de ninguém."""
    bot_id = getattr(getattr(getattr(player, "bot", None), "user", None), "id", None)
    return any(
        not getattr(track, "autoplay", False) and track.requester not in (user_id, bot_id) for track in player.queue
    )
