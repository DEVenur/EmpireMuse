"""Entrada ociosa na call após a confirmação da sessão da Activity."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import disnake

from empiremuse.player.bring import bring_player, join, join_refusal, join_voice
from empiremuse.player.call import bot_channel, look, read_guild_data, voice_channel
from empiremuse.player.results import Actor, Refused
from empiremuse.utils.guild_ban import bans_of

if TYPE_CHECKING:
    from empiremuse.player.service import PlayerControlService

logger = logging.getLogger(__name__)


def _available(service: PlayerControlService, guild_id: int, user_id: int, player: Any = None) -> bool:
    bans = bans_of(service.pool)
    if service._banned(user_id) or (bans is not None and bans.is_banned(guild_id)):
        return False
    for bot in service.pool.get_all_bots():
        existing = bot.music.players.get(guild_id)
        if existing is not None and existing is not player:
            return False
        channel = bot_channel(bot, guild_id)
        voice = voice_channel(bot, guild_id, user_id)
        if channel is not None and channel.id == getattr(voice, "id", None):
            return False
    return True


async def join_activity(service: PlayerControlService, guild_id: int, user_id: int) -> None:
    from empiremuse.utils.music.models.playback_steps import go_idle

    request, entered = object(), False
    try:
        async with service.creating(guild_id):
            if not _available(service, guild_id, user_id):
                return
            call = await bring_player(
                service.pool,
                Actor(user_id, "activity", guild_id),
                guild_id,
                checked=False,
                now=service.now(),
                mark=lambda player, made=False: service.preparing.mark(player, request, made=made),
                voice_only=True,
            )
            if isinstance(call, Refused):
                logger.debug("Entrada da Activity recusada (%s)", call.code)
                return
            bot, player = call.bot, call.player
            async with service._hold(player):
                # A pessoa, as permissões e a lotação podem ter mudado durante a criação.
                data = await read_guild_data(bot, guild_id)
                place = look(call, user_id)
                if (
                    isinstance(place, str)
                    or not isinstance(place.channel, disnake.VoiceChannel)
                    or bot_channel(bot, guild_id) is not None
                    or player.is_connected
                    or player._session_resuming
                    or not _available(service, guild_id, user_id, player)
                ):
                    return
                if refused := join_refusal(bot, bot.get_guild(guild_id), place.channel, data):
                    logger.debug("Entrada da Activity recusada (%s)", refused.code)
                    return
                await join(player, join_voice(player, place.channel), service.now())
                if player.current is None and not player.queue:
                    await go_idle(player)
                entered = True
            service._changed()
    except Exception as error:  # noqa: BLE001 - a sessão já abriu, só o tipo vai ao log
        logger.debug("Falha ao entrar na call da Activity (%s)", type(error).__name__)
    finally:
        await service.preparing.finish(request, refused=not entered)
