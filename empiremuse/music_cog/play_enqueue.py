# -*- coding: utf-8 -*-
"""Montagem da fila, resposta ao usuário e conexão do `/play`."""

import logging
import asyncio
from io import BytesIO
from random import shuffle
from typing import TYPE_CHECKING, Any, Union

import disnake
from yt_dlp import YoutubeDL

from empiremuse import paths
from empiremuse.rules.cover import COVER_TOTAL_TIMEOUT_S, parse_cover_hosts
from empiremuse.utils.bounded_json import read_json
from empiremuse.utils.branding import asset_url
from empiremuse.utils.db import DBModel
from empiremuse.music_cog.player_control import control_of, placement_note
from empiremuse.music_cog.radio_guard import confirm_leave_radio, enqueue_songs
from empiremuse.player.preparing import request_of
from empiremuse.player.results import Actor, Done
from empiremuse.utils.music.checks import (
    can_send_message,
    check_pool_bots,
    check_player_perm,
    drop_dj,
)
from empiremuse.utils.music.cover_fetch import CoverError, CoverFetcher, cover_url
from empiremuse.utils.music.converters import time_format, fix_characters, URL_REG, music_source_image, md_link, md_code
from empiremuse.utils.music.models import SilentYTDLLogger
from empiremuse.utils.music.errors import (
    GenericError,
    NoVoice,
)
from empiremuse.utils.others import (
    CustomContext,
    PlayerControls,
    update_inter,
)
from empiremuse.utils.music.app_emojis import emoji as app_emoji

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from empiremuse.music_cog.play_state import PlayState

PLAYLIST_LOOKUP_TIMEOUT_S = 5.0  # a consulta inteira da playlist no yt-dlp, antes de as músicas entrarem na fila


def _extract_playlist(url: str) -> Any:
    """Os dados da playlist, sem as faixas, com prazo por conexão e sem repetir. Roda numa thread."""
    options = {
        "extract_flat": True,
        "quiet": True,
        "no_warnings": True,
        "lazy_playlist": True,
        "simulate": True,
        "playlistend": 0,
        "cachedir": str(paths.RUNTIME_DIR / ".ytdl_cache"),
        "allowed_extractors": [
            r".*youtube.*",
        ],
        "extractor_args": {"youtubetab": {"skip": ["webpage"]}},
        "socket_timeout": PLAYLIST_LOOKUP_TIMEOUT_S,
        "extractor_retries": 0,
        "logger": SilentYTDLLogger(),
    }
    with YoutubeDL(options) as ydl:
        return ydl.extract_info(url, download=False)


# O corpo da classe usa estes nomes, então eles precisam existir neste módulo.


class PlayEnqueueMixin:
    async def _play_search_tracks(self, req: "PlayState") -> None:
        """Busca as faixas, resolve o bot do player e prepara o embed da resposta."""
        bot = req.bot
        ephemeral = req.ephemeral
        guild = req.guild
        guild_data = req.guild_data
        inter = req.inter
        mix = req.mix
        node = req.node
        player = req.player
        query = req.query
        queue_loaded = req.queue_loaded
        source = req.source
        tracks = req.tracks
        warn_message = req.warn_message

        if not inter.response.is_done():
            await inter.response.defer(ephemeral=ephemeral)

        if not queue_loaded:
            tracks, node = await self.get_tracks(query, inter, inter.author, node=node, source=source, bot=bot, mix=mix)
            tracks = await self.check_player_queue(inter.author, bot, guild.id, tracks)

        try:
            player = bot.music.players[guild.id]
        except KeyError:
            new_bot, guild = await check_pool_bots(inter, check_player=False, bypass_prefix=True, bypass_attribute=True)
            channel = bot.get_channel(inter.channel.id)

            try:
                new_bot.music.players[guild.id]
            except KeyError:
                if new_bot != bot or not guild_data:
                    guild_data = await new_bot.get_data(guild.id, db_name=DBModel.guilds)

                static_player = guild_data["player_controller"]

                if static_player["channel"]:
                    channel, warn_message, message = await self.check_channel(
                        guild_data, inter, channel, guild, new_bot
                    )

            bot = new_bot

        channel = bot.get_channel(inter.channel.id)

        can_send_message(channel, bot.user)

        pos_txt = ""

        embed = disnake.Embed(color=disnake.Colour.red())

        embed.colour = self.bot.get_color(guild.me)

        embed_description = ""

        track_url = ""

        req.bot = bot
        req.channel = channel
        req.embed = embed
        req.embed_description = embed_description
        req.guild = guild
        req.guild_data = guild_data
        req.node = node
        req.player = player
        req.pos_txt = pos_txt
        req.track_url = track_url
        req.tracks = tracks
        req.warn_message = warn_message

    async def _play_select_tracks(self, req: "PlayState") -> bool:
        """Aplica a seleção manual de faixas ou fica com o primeiro resultado."""
        attachment = req.attachment
        embed = req.embed
        inter = req.inter
        manual_selection = req.manual_selection
        msg = req.msg
        original_query = req.original_query
        queue_loaded = req.queue_loaded
        reg_query = req.reg_query
        track_url = req.track_url
        tracks = req.tracks

        if self.bot.pool.song_select_cooldown.get_bucket(inter).get_retry_after() > 0:
            manual_selection = True

        if not queue_loaded and len(tracks) > 1 and manual_selection:
            embed.description = f"**Selecione a(s) música(s) desejada(s) abaixo:**"

            try:
                func = inter.edit_original_message
            except AttributeError:
                func = inter.send

            try:
                add_id = f"_{inter.id}"
            except AttributeError:
                add_id = ""

            tracks = tracks[:25]

            msg = await func(
                embed=embed,
                components=[
                    disnake.ui.Select(
                        placeholder="Resultados:",
                        custom_id=f"track_selection{add_id}",
                        min_values=1,
                        max_values=len(tracks),
                        required=False,
                        options=[
                            disnake.SelectOption(
                                label=f"{n + 1}. {t.title[:96]}",
                                value=f"track_select_{n}",
                                description=f"{t.author[:70]} [{time_format(t.duration)}]",
                            )
                            for n, t in enumerate(tracks)
                        ],
                    )
                ],
            )

            def check_song_selection(i: Union[CustomContext, disnake.MessageInteraction]):
                try:
                    return i.data.custom_id == f"track_selection_{inter.id}" and i.author == inter.author
                except AttributeError:
                    return i.author == inter.author and i.message.id == msg.id

            try:
                select_interaction: disnake.MessageInteraction = await self.bot.wait_for(
                    "dropdown", timeout=45, check=check_song_selection
                )
            except asyncio.TimeoutError:
                try:
                    func = inter.edit_original_message
                except AttributeError:
                    func = msg.edit
                try:
                    await func(
                        embed=disnake.Embed(color=disnake.Colour.red(), description="**Tempo esgotado!**"),
                        view=None,
                    )
                except disnake.NotFound:
                    pass
                return True

            update_inter(inter, select_interaction)

            if len(select_interaction.data.values) > 1:
                indexes = set(int(v[13:]) for v in select_interaction.data.values)

                selected_tracks = []

                for i in indexes:
                    for n, t in enumerate(tracks):
                        if i == n:
                            selected_tracks.append(t)
                            break

                tracks = selected_tracks

            else:
                tracks = tracks[int(select_interaction.data.values[0][13:])]

            if isinstance(inter, CustomContext):
                inter.message = msg

            if reg_query is not None:
                try:
                    reg_query = {"name": tracks.title, "url": tracks.uri}
                except AttributeError:
                    reg_query = {"name": tracks[0].title, "url": tracks[0].uri}

                if not reg_query["url"]:
                    reg_query = None

            await select_interaction.response.defer()

            inter = select_interaction

        elif not queue_loaded:
            tracks = tracks[0]

            if tracks.info.get("sourceName") == "http":
                if tracks.title == "Unknown title":
                    if attachment:
                        tracks.info["title"] = attachment.filename
                    else:
                        tracks.info["title"] = tracks.uri.split("/")[-1]
                    tracks.title = tracks.info["title"]

                tracks.info["uri"] = ""

            elif url_check := URL_REG.match(original_query.strip("<>")):
                track_url = url_check.group()

        req.inter = inter
        req.manual_selection = manual_selection
        req.msg = msg
        req.reg_query = reg_query
        req.track_url = track_url
        req.tracks = tracks
        return False

    async def _play_ensure_player(self, req: "PlayState") -> bool:
        """Garante o bot, as permissões e o player do canal de voz."""
        author = req.author
        bot = req.bot
        channel = req.channel
        guild = req.guild
        guild_data = req.guild_data
        inter = req.inter
        message_inter = req.message_inter
        modal_message_id = req.modal_message_id
        msg = req.msg
        node = req.node
        voice_channel = req.voice_channel

        if not author.voice:
            raise NoVoice()

        if inter.author.id not in voice_channel.voice_states and bot.user.id not in voice_channel.voice_states:
            if not (free_bots := await self.check_available_bot(inter=inter, guild=guild, bot=bot, message=msg)):
                return True

            if free_bots[0] != bot:
                try:
                    voice_channel = bot.get_channel(author.voice.channel.id)
                except AttributeError:
                    raise NoVoice()
                bot = free_bots.pop(0)
                channel = bot.get_channel(channel.id)
                guild = bot.get_guild(guild.id)
                guild_data = await bot.get_data(guild.id, db_name=DBModel.guilds)
                node = None

        await check_player_perm(inter=inter, bot=bot, channel=channel, guild_data=guild_data, adding=True)
        drop_dj(inter)  # quem promove é o ``enqueue``, quando a música entra

        try:
            player = bot.music.players[guild.id]
            control_of(self).preparing.mark(player, request_of(inter))
        except KeyError:
            player = await self.create_player(
                inter=inter,
                bot=bot,
                guild=guild,
                guild_data=guild_data,
                channel=channel,
                message_inter=message_inter,
                node=node,
                modal_message_id=modal_message_id,
            )

        # o ponto único do pedido em R (T-434 §2.2): o passo de confirmação; cancelado ou expirado param aqui. Uma transição desde a resposta
        # muda o epoch e o ``enqueue`` recusa; depois dele, o ``_warn_discarded`` avisa quem pediu (Alicerce s5)
        req.radio_pass = await confirm_leave_radio(self.bot.pool, getattr(inter, "bot", None) or bot, inter, player)
        if req.radio_pass is None:
            return True

        req.bot = bot
        req.channel = channel
        req.guild = guild
        req.guild_data = guild_data
        req.node = node
        req.player = player
        req.voice_channel = voice_channel
        return False

    @staticmethod
    def _enqueued(tracks) -> list:
        if isinstance(tracks, list):
            return tracks
        return list(getattr(tracks, "tracks", None) or ([tracks] if tracks is not None else []))

    async def _warn_discarded(self, req: "PlayState") -> None:
        """A música entrou na fila enquanto uma transição para o modo rádio estava em curso e foi descartada com a fila (G1, m3): quem
        pediu recebe um aviso efêmero, sem voto. O ``radio_epoch`` mudou e nenhuma das faixas está mais na fila nem tocando."""
        player = req.player
        if req.radio_epoch is None or getattr(player, "radio_epoch", None) == req.radio_epoch:
            return
        mine = self._enqueued(req.tracks)
        if not mine or any(t is player.current or t in player.queue for t in mine):
            return
        try:
            await req.inter.send(player.tr("jukebox.radio.discarded"), ephemeral=True)
        except Exception as error:  # noqa: BLE001 - o aviso é cortesia; só o tipo vai ao log
            logger.warning("Aviso de música descartada não enviado (%s)", type(error).__name__)

    async def _play_enqueue(self, req: "PlayState") -> None:
        """Põe o pedido na fila pela porta única, responde e toca; depois guarda o pedido nas recentes da pessoa."""
        # antes de qualquer espera: um apagamento dos dados da pessoa depois disto descarta a gravação das recentes
        read_at = req.user_read_at if req.user_data else self.bot.pool.erasure_tombstones.now()
        tracks, now = self._enqueued(req.tracks), req.force_play == "yes"
        if len(tracks) > 1:
            if req.options == "shuffle":
                shuffle(tracks)
            elif req.options == "reversed":
                tracks.reverse()

        if not isinstance(req.tracks, list) and hasattr(req.tracks, "tracks"):
            await self._play_playlist_artwork(req)

        async def connect(player: Any) -> None:
            req.player = player
            await self._play_connect(req)

        async def announce(player: Any, done: Done) -> None:
            req.player = player  # outro, se o de quando o comando começou saiu durante uma espera
            req.radio_epoch = player.radio_epoch  # a música acabou de entrar: uma rádio daqui em diante a descarta
            req.pos_txt = self._pos_text(done, many=len(tracks) > 1)
            self._play_embed(req, done)
            req.embed_description += placement_note(req.player.tr, done, req.player, asked=now or req.position > 0)
            await self._play_reply(req)
            self.log_request(
                req.player,
                req.inter,
                done.fields["placed"],
                text=req.log_text,
                emoji=req.emoji,
                ephemeral=req.ephemeral,
                warning=req.warn_message,
            )

        accepted = await enqueue_songs(
            control_of(self),
            Actor(req.inter.author.id, "command", req.guild.id, req.bot.user.id),
            req.inter,
            req.player,
            req.radio_pass,
            tracks,
            now=now,
            position=req.position,
            connect=connect,
            announce=announce,
            answer=lambda payload: self._play_answer(req)(embed=None, **payload),
        )
        if not accepted:
            return
        await self.remember_request(req.inter.author.id, req.reg_query, read_at)
        await self._warn_discarded(req)

    @staticmethod
    def _pos_text(done: Done, *, many: bool) -> str:
        if done.fields["placed"] != "position":
            return ""
        return f" (Pos. {done.fields['position']})" if many else f" na posição {done.fields['position']} da fila"

    def _play_embed(self, req: "PlayState", done: Done) -> None:
        """A resposta do que entrou na fila, conforme o pedido era uma música, uma lista ou uma playlist."""
        added = done.fields["tracks"]
        if isinstance(req.tracks, list):
            req.tracks = added
            self._play_tracks_embed(req)
        elif hasattr(req.tracks, "tracks"):
            req.tracks.tracks = added
            self._play_playlist_embed(req)
        else:
            self._play_track_embed(req)

    def _play_track_embed(self, req: "PlayState") -> None:
        """Monta o embed e o texto de log da faixa única."""
        embed = req.embed
        inter = req.inter
        pos_txt = req.pos_txt
        reg_query = req.reg_query
        track_url = req.track_url
        tracks = req.tracks

        duration = time_format(tracks.duration) if not tracks.is_stream else "🔴 Livestream"

        if not track_url:
            track_url = tracks.uri or tracks.search_uri

        log_text = (
            f"{inter.author.mention} adicionou {md_link(tracks.title, track_url, limit=20)}{pos_txt} `({duration})`."
        )

        loadtype = "track"

        embed.set_author(
            name="⠂" + fix_characters(tracks.single_title, 35),
            url=track_url,
            icon_url=music_source_image(tracks.info["sourceName"]),
        )
        embed.set_thumbnail(url=tracks.thumb)
        embed.description = f"{md_code(tracks.author, limit=15)}**┃**`{time_format(tracks.duration) if not tracks.is_stream else '🔴 Livestream'}`**┃**{inter.author.mention}"
        emoji = "🎵"
        if reg_query is not None and tracks.uri:
            reg_query = {"name": tracks.title, "url": tracks.uri}

        req.emoji = emoji
        req.loadtype = loadtype
        req.log_text = log_text
        req.reg_query = reg_query
        req.track_url = track_url

    def _play_tracks_embed(self, req: "PlayState") -> None:
        """Monta o embed e o texto de log da lista de faixas (busca ou fila salva)."""
        embed = req.embed
        embed_description = req.embed_description
        inter = req.inter
        pos_txt = req.pos_txt
        query = req.query
        queue_loaded = req.queue_loaded
        source = req.source
        tracks = req.tracks

        total_duration = 0

        for t in tracks:
            if not t.is_stream:
                total_duration += t.duration

        if queue_loaded:
            log_text = f"{inter.author.mention} adicionou `{len(tracks)} músicas` via: {query[7:]}."
            title = f"Usando músicas salvas de {inter.author.display_name}"
            icon_url = asset_url("ui_floppy_save_icon.png")

            desc = ""

            tracks_playlists = {}

            for t in tracks:
                if t.playlist_name:
                    key = (t.playlist_url, t.playlist_name)
                    tracks_playlists[key] = tracks_playlists.get(key, 0) + 1

            if tracks_playlists:
                embed_description += (
                    "\n### Playlists carregadas:\n"
                    + "\n".join(
                        f"{md_link(name, url)} `- {count} música{'s'[: count ^ 1]}` "
                        for (url, name), count in tracks_playlists.items()
                    )
                    + "\n"
                )

        else:
            query = fix_characters(query.replace(f"{source}:", "", 1), 25)
            title = "Músicas adicionadas:"
            icon_url = music_source_image(tracks[0].info["sourceName"])
            log_text = f"{inter.author.mention} adicionou `{len(tracks)} músicas` via busca: `{query}`{pos_txt}."
            desc = "\n".join(
                f"` {c + 1}. ` {md_link(t.title, t.uri, limit=75)} `{time_format(t.duration)}`"
                for c, t in enumerate(tracks)
            )

        embed.set_author(name="⠂" + title, icon_url=icon_url)
        embed.set_thumbnail(url=tracks[0].thumb)
        embed.description = (
            desc
            or f"`{(tcount := len(tracks))} música{'s'[: tcount ^ 1]}`**┃**`{time_format(total_duration)}`**┃**{inter.author.mention}"
        )
        emoji = "🎶"

        req.embed_description = embed_description
        req.emoji = emoji
        req.log_text = log_text
        req.query = query

    async def _play_playlist_artwork(self, req: "PlayState") -> None:
        """Obtém a arte da playlist do YouTube."""
        bot = req.bot
        image_file = req.image_file
        inter = req.inter
        query = req.query
        tracks = req.tracks

        if tracks.tracks[0].info["sourceName"] == "youtube":
            try:
                q = f"https://www.youtube.com/playlist?list={query.split('&list=')[1]}"
            except Exception:
                q = query

            if not await bot.is_owner(inter.author):
                try:
                    # a URL do usuário vai codificada num único parâmetro; corpo e prazo limitados, sem seguir redirect
                    playlist_data = await read_json("https://www.youtube.com/oembed", {"url": q}, COVER_TOTAL_TIMEOUT_S)
                    tracks.data["playlistInfo"]["thumb"] = playlist_data["thumbnail_url"]
                except Exception as e:
                    logger.warning("Falha ao obter artwork da playlist (oembed): %s", type(e).__name__)

            else:
                try:
                    # a espera pela thread também conta no prazo; ela não para no meio, e o yt-dlp abre e fecha dentro dela
                    playlist_data = await asyncio.wait_for(
                        bot.loop.run_in_executor(None, _extract_playlist, q), PLAYLIST_LOOKUP_TIMEOUT_S
                    )

                    thumb = playlist_data["thumbnails"][0]["url"]
                    url = cover_url(thumb)
                    if url is None:
                        raise CoverError("url")
                    # corpo e prazo limitados, sem seguir redirect; qualquer host público, como o YouTube devolver
                    image = await CoverFetcher(parse_cover_hosts("*"))(url)
                    image_file = disnake.File(fp=BytesIO(image), filename=f"{playlist_data['id']}.jpg")
                    tracks.data["playlistInfo"]["thumb"] = thumb
                except Exception as e:
                    logger.warning("Falha ao obter artwork da playlist: %s", type(e).__name__)

        req.image_file = image_file

    def _play_playlist_embed(self, req: "PlayState") -> None:
        """Monta o embed e o texto de log da playlist."""
        embed = req.embed
        image_file = req.image_file
        inter = req.inter
        pos_txt = req.pos_txt
        reg_query = req.reg_query
        tracks = req.tracks

        loadtype = "playlist"

        log_text = f"{inter.author.mention} adicionou a playlist {md_link(tracks.name, tracks.url, limit=20)}{pos_txt} `({len(tracks.tracks)})`."

        total_duration = 0

        for t in tracks.tracks:
            if not t.is_stream:
                total_duration += t.duration

        try:
            embed.set_author(
                name="⠂" + fix_characters(tracks.name, 35),
                url=tracks.url or None,
                icon_url=music_source_image(tracks.tracks[0].info["sourceName"]),
            )
        except KeyError:
            embed.set_author(
                name="⠂ Spotify Playlist", icon_url=music_source_image(tracks.tracks[0].info["sourceName"])
            )

        if image_file:
            embed.set_thumbnail(f"attachment://{image_file.filename}")
        else:
            embed.set_thumbnail(url=tracks.thumb)
        embed.description = f"`{(tcount := len(tracks.tracks))} música{'s'[: tcount ^ 1]}`**┃**`{time_format(total_duration)}`**┃**{inter.author.mention}"
        emoji = "🎶"

        if reg_query is not None and tracks.uri:
            reg_query = {"name": tracks.name, "url": tracks.uri}

        req.emoji = emoji
        req.loadtype = loadtype
        req.log_text = log_text
        req.reg_query = reg_query

    @staticmethod
    def _play_answer(req: "PlayState") -> Any:
        """Por onde o ``/play`` responde: a resposta adiada, a mensagem do menu ou uma nova."""
        inter = req.inter
        try:
            return inter.edit_original_message
        except AttributeError:
            if req.msg:
                return req.msg.edit
            return inter.message.edit if inter.message.author.id == req.bot.user.id else inter.send

    async def _play_reply(self, req: "PlayState") -> None:
        """Responde ao usuário com o embed e os botões."""
        bot = req.bot
        embed = req.embed
        embed_description = req.embed_description
        image_file = req.image_file
        inter = req.inter
        is_pin = req.is_pin
        loadtype = req.loadtype
        mix = req.mix
        original_bot = req.original_bot
        player = req.player
        user_data = req.user_data
        voice_channel = req.voice_channel

        embed.description += player.controller_link

        player.drop_suggestion()

        if not is_pin:
            if not player.is_connected:
                try:
                    embed.description += f"\n`Canal de voz:` {voice_channel.mention}"
                except AttributeError:
                    pass

            embed.description += embed_description

            func = self._play_answer(req)

            footer_txt = (
                f"`♾️` {md_link(user_data['lastfm']['username'], f'https://www.last.fm/user/{user_data["lastfm"]["username"]}')}"
                if user_data["lastfm"]["sessionkey"] and user_data["lastfm"]["scrobble"]
                else ""
            )

            try:
                if original_bot.user.id != self.bot.user.id:
                    embed.description += f"\n-# **Via:** {bot.user.mention}" + (f" ⠂{footer_txt}" if footer_txt else "")
                elif footer_txt:
                    embed.description += f"\n-# {footer_txt}"
            except AttributeError:
                if footer_txt:
                    embed.description += f"\n-# {footer_txt}"

            if mix:
                components = []

            elif loadtype == "track":
                components = [
                    disnake.ui.Button(
                        emoji=app_emoji(self.bot, "loved"), label="Favoritar", custom_id=PlayerControls.embed_add_fav
                    ),
                    disnake.ui.Button(
                        emoji=app_emoji(self.bot, "play"),
                        label="Tocar" + (" agora" if (player.current and player.current.autoplay) else ""),
                        custom_id=PlayerControls.embed_forceplay,
                    ),
                    disnake.ui.Button(
                        emoji=app_emoji(self.bot, "add_music"),
                        label="Adicionar na fila",
                        custom_id=PlayerControls.embed_enqueue_track,
                    ),
                ]

            elif loadtype == "playlist":
                try:
                    self.bot.pool.enqueue_playlist_embed_cooldown.get_bucket(inter).update_rate_limit()
                except Exception:
                    pass
                components = [
                    disnake.ui.Button(
                        emoji=app_emoji(self.bot, "loved"), label="Favoritar", custom_id=PlayerControls.embed_add_fav
                    ),
                    disnake.ui.Button(
                        emoji=app_emoji(self.bot, "add_music"),
                        label="Adicionar na fila",
                        custom_id=PlayerControls.embed_enqueue_playlist,
                    ),
                ]
            else:
                components = None

            kw_embed = {"components": components} if components else {"view": None}
            if image_file:
                kw_embed["file"] = image_file
            await func(embed=embed, **kw_embed)

    async def _play_connect(self, req: "PlayState") -> None:
        """Conecta ao canal de voz, se preciso."""
        bot = req.bot
        guild = req.guild
        guild_data = req.guild_data
        inter = req.inter
        player = req.player
        voice_channel = req.voice_channel

        if not player.is_connected:
            try:
                guild_data["check_other_bots_in_vc"]
            except KeyError:
                guild_data = await bot.get_data(guild.id, db_name=DBModel.guilds)

            if isinstance(voice_channel, disnake.StageChannel):
                player.stage_title_event = False

            await self.do_connect(
                inter,
                channel=voice_channel,
                check_other_bots_in_vc=guild_data["check_other_bots_in_vc"],
                bot=bot,
                me=player.guild.me,
            )

        req.guild_data = guild_data
