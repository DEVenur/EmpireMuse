# -*- coding: utf-8 -*-
"""Botões da mensagem de embed do player (tocar, adicionar à fila e favoritar o link)."""

import asyncio
from typing import Union, Optional

import disnake
from disnake.ext import commands

import empiremuse.wavelink as wavelink
from empiremuse.rules.errors import RuleError
from empiremuse.rules.favorites import save_track
from empiremuse.utils.client import BotCore
from empiremuse.utils.db import DBModel
from empiremuse.utils.music.checks import (
    is_dj,
    can_connect,
    check_player_perm,
    drop_dj,
)
from empiremuse.utils.music.converters import URL_REG, md_link
from empiremuse.utils.music.errors import (
    GenericError,
)
from empiremuse.utils.music.guild_text import guild_text
from empiremuse.music_cog.player_control import control_of, finish, placement_note
from empiremuse.music_cog.radio_guard import RadioPass, confirm_leave_radio, enqueue_songs
from empiremuse.player.bring import join_voice
from empiremuse.player.preparing import request_of
from empiremuse.player.refs import asked_again
from empiremuse.player.results import Actor, Done
from empiremuse.utils.music.user_limits import quota_for, track_fav_error_text
from empiremuse.utils.music.interactions import (
    SelectInteraction,
)
from empiremuse.utils.music.models import (
    LavalinkPlayer,
)
from empiremuse.utils.others import (
    send_idle_embed,
    PlayerControls,
    music_source_emoji_url,
)
from empiremuse.utils.user_docs import Skip, change_user_doc


async def _pc_embed_resolve(self, req):
    """Valida o link do embed e resolve o bot, o player e o autor."""
    interaction = req.interaction

    try:
        if not (url := interaction.message.embeds[0].author.url):
            if not (matches := URL_REG.findall(interaction.message.embeds[0].description)):
                return True
            url = matches[0].split(">")[0]
    except Exception:
        return True

    try:
        await self.player_interaction_concurrency.acquire(interaction)
    except Exception:
        raise GenericError((await self.bot.pool.i18n.ack_for_guild(interaction))("player.a_song_is_being_processed"))

    bot: Optional[BotCore] = None
    player: Optional[LavalinkPlayer] = None
    channel: Union[disnake.TextChannel, disnake.VoiceChannel, disnake.StageChannel, disnake.Thread] = None
    author: Optional[disnake.Member] = None

    for b in sorted(self.bot.pool.get_all_bots(), key=lambda b: b.identifier, reverse=True):
        try:
            p = b.music.players[interaction.guild_id]
        except KeyError:
            if c := b.get_channel(interaction.channel_id):
                bot = b
                channel = c
                author = c.guild.get_member(interaction.author.id)
            continue

        if p.guild.me.voice and interaction.author.id in p.guild.me.voice.channel.voice_states:
            if p.locked:
                raise GenericError(
                    (await self.bot.pool.i18n.ack_for_guild(interaction))("player.this_action_cannot_be_run")
                )

            player = p
            bot = b
            channel = player.text_channel
            author = p.guild.get_member(interaction.author.id)
            break

    if not channel:
        raise GenericError((await self.bot.pool.i18n.ack_for_guild(interaction))("player.there_are_no_bots_available"))

    if not author.voice:
        raise GenericError((await self.bot.pool.i18n.ack_for_guild(interaction))("player.you_must_join_a_voice"))

    try:
        node = player.node
    except Exception:
        node: Optional[wavelink.Node] = None

    try:
        interaction.author = author
    except AttributeError:
        pass

    await check_player_perm(inter=interaction, bot=bot, channel=interaction.channel, adding=True)
    drop_dj(interaction)  # quem promove é o ``enqueue``, quando a música entra
    if player:
        control_of(self).preparing.mark(player, request_of(interaction))

    vc_id: int = author.voice.channel.id

    can_connect(channel=author.voice.channel, guild=channel.guild)

    await interaction.response.defer()

    req.author = author
    req.bot = bot
    req.channel = channel
    req.node = node
    req.player = player
    req.url = url
    req.vc_id = vc_id
    return False


def embed_actor(req) -> Actor:
    """Quem apertou o botão do embed, com o bot que ``_pc_embed_resolve`` achou: o clique pode chegar a outro bot do pool."""
    return Actor(req.interaction.author.id, "button", req.interaction.guild_id, req.bot.user.id)


async def _pc_embed_enqueue(self, req, player, passed: RadioPass, tracks, announce, *, now: bool = False) -> None:
    """O pedido do embed pela porta única."""

    async def connect(player) -> None:
        await join_voice(player, req.bot.get_channel(req.vc_id))

    await enqueue_songs(
        control_of(self),
        embed_actor(req),
        req.interaction,
        player,
        passed,
        tracks,
        now=now,
        connect=connect,
        announce=announce,
    )


async def _pc_embed_playlist(self, req):
    """Adiciona a playlist do embed na fila do player."""
    author = req.author
    bot = req.bot
    channel = req.channel
    interaction = req.interaction
    node = req.node
    player = req.player
    url = req.url

    if retry_after := self.bot.pool.enqueue_playlist_embed_cooldown.get_bucket(interaction).update_rate_limit():
        tr = player.tr if player else await self.bot.pool.i18n.ack_for_guild(interaction)
        raise GenericError(tr("player.cooldown.playlist", count=int(retry_after)))

    if not player:
        player = await self.create_player(inter=interaction, bot=bot, guild=channel.guild, channel=channel, node=node)

    await self.check_player_queue(interaction.author, bot, interaction.guild_id)
    result, node = await self.get_tracks(url, interaction, author, source=False, node=player.node, bot=bot)
    result = await self.check_player_queue(interaction.author, bot, interaction.guild_id, tracks=result)
    # a porta do modo rádio logo antes de enfileirar, depois da busca (Alicerce N-m1)
    passed = await confirm_leave_radio(self.bot.pool, self.bot, interaction, player)
    if passed is None:
        return

    async def announce(player, done: Done) -> None:
        await interaction.send(
            player.tr(
                "player.the_playlist_was_added_successfully",
                mention=str(interaction.author.mention),
                md_link=str(md_link(result.name, url)),
                controller_link=str(player.controller_link),
            )
            + placement_note(player.tr, done, player),
            ephemeral=True,
        )

    await _pc_embed_enqueue(self, req, player, passed, result.tracks, announce)

    req.node = node
    req.player = player


async def _pc_embed_find_track(self, req):
    """Procura a faixa do embed na fila, nas tocadas e nas com falha."""
    bot = req.bot
    control = req.control
    interaction = req.interaction
    player = req.player
    url = req.url

    track = []
    seek_status = False

    if player:
        if (
            control == PlayerControls.embed_forceplay
            and player.current
            and (player.current.uri.startswith(url) or url.startswith(player.current.uri))
        ):
            # o bot que toca, não o que recebeu o clique
            result = await control_of(self).seek(
                embed_actor(req), 0, expected_track=player.current.unique_id
            )  # recomeçar segue a regra de avançar, com a trava de palco dela
            await finish(interaction, player, result)
            player.set_command_log(player.tr("player.went_back_to_the_start"), emoji="⏪")
            await asyncio.sleep(3)
            await player.update_stage_topic()
            await asyncio.sleep(7)
            seek_status = True

        else:
            # só procura: a faixa sai da lista de onde veio no ``enqueue``, depois da porta do modo rádio. Um pedido que para na porta (cancelado,
            # expirado, votação aberta, recusa) não muda a fila nem o histórico (Crivo MI-D1)
            for found in (player.queue, player.played, player.failed_tracks):
                t = next((t for t in found if t.uri.startswith(url) or url.startswith(t.uri)), None)
                if t is not None:
                    # a da fila continua de quem a pediu; a do histórico é um pedido novo
                    track = [t if found is player.queue else asked_again(t, interaction.author.id)]
                    break

    req.seek_status = seek_status
    req.track = track


async def _pc_embed_track(self, req):
    """Adiciona a faixa do embed na fila ou toca na hora."""
    author = req.author
    bot = req.bot
    channel = req.channel
    control = req.control
    interaction = req.interaction
    node = req.node
    player = req.player
    seek_status = req.seek_status
    track = req.track
    url = req.url

    if not seek_status:
        if not track:
            if retry_after := self.bot.pool.enqueue_track_embed_cooldown.get_bucket(interaction).update_rate_limit():
                tr = player.tr if player else await self.bot.pool.i18n.ack_for_guild(interaction)
                raise GenericError(tr("player.cooldown.song", count=int(retry_after)))

            if control == PlayerControls.embed_enqueue_track:
                await self.check_player_queue(interaction.author, bot, interaction.guild_id)
            result, node = await self.get_tracks(url, interaction, author, source=False, node=node, bot=bot)

            track = result

        now = control == PlayerControls.embed_forceplay
        if not player:
            player = await self.create_player(
                inter=interaction, bot=bot, guild=channel.guild, channel=channel, node=node
            )
        if control == PlayerControls.embed_enqueue_track:
            await self.check_player_queue(interaction.author, bot, interaction.guild_id)
        passed = await confirm_leave_radio(self.bot.pool, self.bot, interaction, player)
        if passed is None:
            return  # a porta do modo rádio logo antes de enfileirar (Alicerce N-m1)

        async def announce(player, done: Done) -> None:
            self.log_request(player, interaction, done.fields["placed"], text="", emoji="", ephemeral=False, warning="")
            if done.fields["placed"] == "now":
                return
            single = isinstance(track, list)
            key = "player.the_song_was_added_to" if single else "player.the_playlist_was_added_to"
            link = md_link(track[0].title, track[0].uri) if single else md_link(track.name, track.url)
            note = placement_note(player.tr, done, player, asked=now)
            added = player.tr(
                key,
                mention=str(author.mention),
                md_link=str(link),
                controller_link=str(player.controller_link),
            )
            await interaction.send(added + note if done.fields["added"] else note.lstrip(), ephemeral=True)

        # da busca vem uma lista de resultados: vale o primeiro
        await _pc_embed_enqueue(
            self, req, player, passed, track[:1] if isinstance(track, list) else track.tracks, announce, now=now
        )

    req.node = node
    req.player = player
    req.track = track


async def _pc_fav_embed_save(self, req):
    """Salva o link do embed nos favoritos do usuário."""
    interaction = req.interaction

    try:
        embed = interaction.message.embeds[0]
    except IndexError:
        await interaction.send("A embed da mensagem foi removida...", ephemeral=True)
        return True

    if retry_after := self.bot.pool.add_fav_embed_cooldown.get_bucket(interaction).update_rate_limit():
        await interaction.send(
            (await self.bot.pool.i18n.ack_for_guild(interaction))("player.cooldown.favorite", count=int(retry_after)),
            ephemeral=True,
        )
        return True

    # antes de qualquer espera (defer e cota): um apagamento depois disto descarta a gravação
    read_at = self.bot.pool.erasure_tombstones.now()
    await interaction.response.defer()

    limit = await quota_for(self.bot, interaction.author, "MAX_USER_FAVS")

    def save(doc: dict) -> Union[Skip, str]:
        saved = save_track(doc["fav_links"], embed.author.name[1:], embed.author.url, limit=limit)
        if isinstance(saved, RuleError):
            return Skip(saved)
        doc["fav_links"] = saved.entries
        return saved.name

    # relido e alterado sob o lock do usuário: nada do documento lido antes volta ao banco
    change = await change_user_doc(self.bot, interaction.author.id, save, read_at=read_at)
    if change.erased:
        await interaction.edit_original_message(
            await guild_text(self.bot, interaction.guild, "erasure.erased_while_saving")
        )
        return True
    if not change.saved:
        await interaction.edit_original_message(track_fav_error_text(change.result))
        return True

    req.embed = embed
    req.fav_name = change.result
    req.user_data = change.doc
    return False


async def _pc_fav_embed_reply(self, req):
    """Responde ao usuário depois de favoritar o link do embed."""
    embed = req.embed
    fav_name = req.fav_name
    interaction = req.interaction
    user_data = req.user_data

    global_data = await self.bot.get_global_data(interaction.guild_id, db_name=DBModel.guilds)

    try:
        cmd = (
            f"</play:"
            + str(self.bot.get_global_command_named("play", cmd_type=disnake.ApplicationCommandType.chat_input).id)
            + ">"
        )
    except AttributeError:
        cmd = "/play"

    try:
        interaction.message.embeds[0].fields[0].value = f"{interaction.author.mention} " + interaction.message.embeds[
            0
        ].fields[0].value.replace(interaction.author.mention, "")
    except IndexError:
        interaction.message.embeds[0].add_field(
            name="**Membros que favoritaram o link:**", value=interaction.author.mention
        )

    await interaction.send(
        embed=disnake.Embed(
            description=(await self.bot.pool.i18n.for_guild(req.interaction.guild))(
                "player.was_added_to_your_favorites",
                md_link=str(md_link(fav_name, embed.author.url)),
                cmd=str(cmd),
                v=str(global_data["prefix"] or self.bot.default_prefix),
                name=str(self.play_legacy.name),
            )
        ).set_footer(
            text=f"Caso queira ver todos os seus favoritos use o comando {global_data['prefix'] or self.bot.default_prefix}{self.fav_manager_legacy.name}"
        ),
        ephemeral=True,
    )

    if not interaction.message.flags.ephemeral:
        if not interaction.guild:
            await (await interaction.original_response()).edit(embed=interaction.message.embeds[0])
        else:
            await interaction.message.edit(embed=interaction.message.embeds[0])

    req.cmd = cmd
