# -*- coding: utf-8 -*-
"""Etapas de `/queue move` (filtros, seleção das faixas e resposta)."""

import traceback
from random import shuffle
from typing import Union, Optional

import disnake
from disnake.ext import commands

from empiremuse.utils.music.guild_text import guild_text
from empiremuse.utils.music.checks import (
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
from empiremuse.utils.music.app_emojis import emoji as app_emoji


async def _qm_filters(self, req):
    """Valida os argumentos e monta a lista de filtros."""
    absent_members = req.absent_members
    duplicates = req.duplicates
    inter = req.inter
    max_duration = req.max_duration
    min_duration = req.min_duration
    playlist = req.playlist
    range_end = req.range_end
    range_start = req.range_start
    song_author = req.song_author
    song_name = req.song_name
    user = req.user

    if min_duration and max_duration:
        raise GenericError(
            await guild_text(
                inter.bot,
                inter.guild,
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

    if not player.queue and not player.queue_autoplay:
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

    if not filters and not range_start and not range_end:
        raise GenericError(await guild_text(bot, inter.guild, "legacy.queue.move_needs_option"))

    req.bot = bot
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


async def _qm_range(self, req):
    """Resolve o player e o intervalo de posições da fila."""
    amount = req.amount
    bot = req.bot
    case_sensitive = req.case_sensitive
    filters = req.filters
    inter = req.inter
    player = req.player
    range_end = req.range_end
    range_start = req.range_start
    song_name = req.song_name
    tracklist = req.tracklist
    txt = req.txt

    indexes = None

    try:
        has_id = song_name.split(" || ID > ")[1]
    except Exception:
        has_id = isinstance(inter, CustomContext)

    if range_start > 0 and range_end > 0:
        if range_start >= range_end:
            raise GenericError(await guild_text(bot, inter.guild, "legacy.queue.range_end_after_start"))

        song_list = list(player.queue)[range_start - 1 : -(range_end - 1)]
        txt.append(
            await guild_text(bot, inter.guild, "legacy.queue.mv_range_start", n=range_start)
            + "\n"
            + await guild_text(bot, inter.guild, "legacy.queue.mv_range_end", n=range_end)
        )

    elif range_start > 0:
        song_list = list(player.queue)[range_start - 1 :]
        txt.append(await guild_text(bot, inter.guild, "legacy.queue.mv_range_start", n=range_start))
    elif range_end > 0:
        song_list = list(player.queue)[: -(range_end - 1)]
        txt.append(await guild_text(bot, inter.guild, "legacy.queue.mv_range_end", n=range_end))
    elif song_name and has_id and filters == ["song_name"] and amount is None:
        indexes = queue_track_index(inter, bot, song_name, match_count=1, case_sensitive=case_sensitive)
        tracklist.extend(track for _, track in indexes)
        song_list = []

    else:
        song_list = list(player.queue)

    req.indexes = indexes
    req.song_list = song_list


async def _qm_filter_texts(self, req):
    """Monta o texto dos filtros usados."""
    final_filters = req.final_filters
    max_duration = req.max_duration
    min_duration = req.min_duration
    playlist_hyperlink = req.playlist_hyperlink
    song_author = req.song_author
    song_name = req.song_name
    txt = req.txt
    user = req.user
    tr = await req.bot.pool.i18n.for_guild(req.inter.guild)

    try:
        final_filters.remove("song_name")
        txt.append(tr("legacy.queue.mv_name", value=md_code(song_name)))
    except Exception:
        pass

    try:
        final_filters.remove("song_author")
        txt.append(tr("legacy.queue.mv_author", value=md_code(song_author)))
    except Exception:
        pass

    try:
        final_filters.remove("user")
        txt.append(tr("legacy.queue.mv_user", value=user.mention))
    except Exception:
        pass

    try:
        final_filters.remove("playlist")
        txt.append(tr("legacy.queue.mv_playlist", value=" | ".join(playlist_hyperlink)))
    except Exception:
        pass

    try:
        final_filters.remove("time_below")
        txt.append(tr("legacy.queue.mv_time_below", value=time_format(min_duration)))
    except Exception:
        pass

    try:
        final_filters.remove("time_above")
        txt.append(tr("legacy.queue.mv_time_above", value=time_format(max_duration)))
    except Exception:
        pass

    try:
        final_filters.remove("duplicates")
        txt.append(tr("legacy.queue.mv_duplicates"))
    except Exception:
        pass

    try:
        final_filters.remove("absent_members")
        txt.append(tr("legacy.queue.mv_absent"))
    except Exception:
        pass


async def _qm_move(self, req):
    """Move as faixas para a posição pedida e responde."""
    indexes = req.indexes
    inter = req.inter
    position = req.position
    tracklist = req.tracklist
    txt = req.txt
    tr = await req.bot.pool.i18n.for_guild(inter.guild)

    components = [
        disnake.ui.Button(
            emoji=app_emoji(inter.bot, "play"),
            label=tr("legacy.queue.mv_play_now"),
            custom_id=PlayerControls.embed_forceplay,
        ),
    ]

    if indexes:
        track = tracklist[0]
        txt = [
            tr(
                "legacy.queue.mv_one_log",
                track=md_link(track.title, track.uri or track.search_uri, limit=25),
                position=position,
            ),
            tr(
                "legacy.queue.mv_one_msg",
                user=inter.author.mention,
                position=position,
                track=md_link(track.title, track.uri or track.search_uri, limit=43),
            ),
        ]

        await req.reply.message(txt, emoji="↪️", components=components)

    else:
        moved_tracks = len(tracklist)

        moved_tracks_txt = moved_tracks if moved_tracks == 1 else f"[{position}-{position + moved_tracks - 1}]"

        msg_txt = (
            tr("legacy.queue.mv_many_msg", count=moved_tracks, user=inter.author.mention, range=moved_tracks_txt)
            + "\n"
            + "\n".join(f"`{position + n}.` {md_link(t.title, t.uri, limit=45)}" for n, t in enumerate(tracklist[:7]))
        )

        if (track_extra := (moved_tracks - 7)) > 0:
            msg_txt += "\n" + tr("legacy.queue.mv_more", count=track_extra)

        msg_txt += "\n" + tr("legacy.queue.mv_filters", count=len(txt)) + "\n" + "\n".join(txt)

        txt = [
            tr("legacy.queue.mv_many_log", count=moved_tracks, position=position),
            msg_txt,
        ]

        await req.reply.message(txt, emoji="↪️", force=True, thumb=tracklist[0].thumb, components=components)

    req.txt = txt
