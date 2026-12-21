# -*- coding: utf-8 -*-
"""Etapas de `/queue clear` (filtros, intervalo, remoção das faixas e resposta)."""

import traceback
from random import shuffle
from typing import Union, Optional

import disnake
from disnake.ext import commands

from empiremuse.utils.music.guild_text import guild_text
from empiremuse.utils.music.checks import (
    drop_dj,
    check_voice,
    has_player,
    is_dj,
    check_pool_bots,
    check_queue_loading,
)
from empiremuse.utils.music.converters import time_format, string_to_seconds, md_link, md_code
from empiremuse.utils.music.errors import (
    GenericError,
)
from empiremuse.utils.music.interactions import (
    QueueInteraction,
)
from empiremuse.utils.music.models import (
    LavalinkPlayer,
)
from empiremuse.utils.others import (
    CustomContext,
    PlayerControls,
    queue_track_index,
    pool_command,
    CommandArgparse,
)

# O corpo da classe usa estes nomes, então eles precisam existir neste módulo.
from empiremuse.music_cog.shared import (
    DESC_PREFIX as desc_prefix,
    remove_mc,
    queue_manipulation_cd,
)


async def _qc_filters(self, req):
    """Valida os argumentos e monta a lista de filtros."""
    absent_members = req.absent_members
    duplicates = req.duplicates
    inter = req.inter

    max_duration = req.max_duration
    min_duration = req.min_duration
    playlist = req.playlist
    song_author = req.song_author
    song_name = req.song_name
    user = req.user

    if min_duration and max_duration:
        raise GenericError(
            await guild_text(
                req.inter.bot,
                req.inter.guild,
                "legacy.queue.one_duration_option",
                below="duração_abaixo_de",
                above="duração_acima_de",
            )
        )

    try:
        bot = inter.music_bot
    except AttributeError:
        bot = inter.bot

    player: LavalinkPlayer = bot.music.players[inter.guild_id]

    if not player.queue:
        raise GenericError(await guild_text(bot, inter.guild, "legacy.queue.empty"))

    filters = []
    final_filters = set()

    txt = []
    playlist_hyperlink = set()

    tracklist = []

    if song_name:
        song_name = song_name.replace("️", "")
        filters.append("song_name")
    if song_author:
        song_author = song_author.replace("️", "")
        filters.append("song_author")
    if user:
        filters.append("user")
    if playlist:
        playlist = playlist.replace("️", "")
        filters.append("playlist")
    if min_duration:
        filters.append("time_below")
        min_duration = string_to_seconds(min_duration) * 1000
    if max_duration:
        filters.append("time_above")
        max_duration = string_to_seconds(max_duration) * 1000
    if absent_members:
        filters.append("absent_members")
    if duplicates:
        filters.append("duplicates")

    req.filters = filters
    req.final_filters = final_filters
    req.max_duration = max_duration
    req.min_duration = min_duration
    req.player = player
    req.playlist = playlist
    req.playlist_hyperlink = playlist_hyperlink
    req.song_author = song_author
    req.song_name = song_name
    req.tracklist = tracklist
    req.txt = txt


async def _qc_range(self, req):
    """Resolve o intervalo de posições da fila."""
    player = req.player
    range_end = req.range_end
    range_start = req.range_start
    txt = req.txt

    if range_start > 0 and range_end > 0:
        if range_start >= range_end:
            raise GenericError(await guild_text(req.inter.bot, req.inter.guild, "legacy.queue.range_end_after_start"))

        song_list = list(player.queue)[range_start - 1 : -(range_end - 1)]
        txt.append(
            await guild_text(
                req.inter.bot, req.inter.guild, "legacy.queue.range_both", start=range_start, end=range_end
            )
        )

    elif range_start > 0:
        song_list = list(player.queue)[range_start - 1 :]
        txt.append(await guild_text(req.inter.bot, req.inter.guild, "legacy.queue.range_start", start=range_start))
    elif range_end > 0:
        song_list = list(player.queue)[: -(range_end - 1)]
        txt.append(await guild_text(req.inter.bot, req.inter.guild, "legacy.queue.range_end", end=range_end))
    else:
        song_list = list(player.queue)

    req.song_list = song_list


async def _qc_report(self, req):
    """Monta o texto dos filtros usados e o resumo da remoção."""
    deleted_tracks = len(req.tracklist)
    final_filters = req.final_filters
    inter = req.inter

    async def say(key: str, **values) -> str:
        return await guild_text(inter.bot, inter.guild, key, **values)

    max_duration = req.max_duration
    min_duration = req.min_duration
    playlist_hyperlink = req.playlist_hyperlink
    song_author = req.song_author
    song_name = req.song_name
    tracklist = req.tracklist
    txt = req.txt
    user = req.user

    try:
        final_filters.remove("song_name")
        txt.append(await say("legacy.queue.filter_name", name=md_code(song_name)))
    except Exception:
        pass

    try:
        final_filters.remove("song_author")
        txt.append(await say("legacy.queue.filter_author", name=md_code(song_author)))
    except Exception:
        pass

    try:
        final_filters.remove("user")
        txt.append(await say("legacy.queue.filter_user", user=user.mention))
    except Exception:
        pass

    try:
        final_filters.remove("playlist")
        txt.append(await say("legacy.queue.filter_playlist", playlist=" | ".join(playlist_hyperlink)))
    except Exception:
        pass

    try:
        final_filters.remove("time_below")
        txt.append(await say("legacy.queue.filter_min", time=time_format(min_duration)))
    except Exception:
        pass

    try:
        final_filters.remove("time_above")
        txt.append(await say("legacy.queue.filter_max", time=time_format(max_duration)))
    except Exception:
        pass

    try:
        final_filters.remove("duplicates")
        txt.append(await say("legacy.queue.filter_duplicates"))
    except Exception:
        pass

    try:
        final_filters.remove("absent_members")
        txt.append(await say("legacy.queue.filter_absent"))
    except Exception:
        pass

    msg_txt = await say(
        "legacy.queue.cleared_head",
        count=deleted_tracks,
        user=inter.author.mention,
        list="\n".join(md_link(t.title, t.uri, limit=45) for t in tracklist[:7]),
    )

    if (trackcount := (len(tracklist) - 7)) > 0:
        msg_txt += await say("legacy.queue.cleared_more", count=trackcount)

    msg_txt += await say("legacy.queue.cleared_filters", count=len(txt), filters="\n".join(txt))

    txt = [await say("legacy.queue.cleared_log", count=deleted_tracks), msg_txt]

    req.txt = txt
    return False
