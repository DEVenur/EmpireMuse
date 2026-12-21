# -*- coding: utf-8 -*-

import disnake
from disnake.ext import commands

from empiremuse.utils.music.guild_text import guild_text
from empiremuse.music_cog.player_control import Reply, actor_of, control_of, finish, seen_track, vote_lines
from empiremuse.music_cog.radio_guard import ask_leave_radio
from empiremuse.i18n import localized
from empiremuse.player.results import Refused, Result, Voted
from empiremuse.rules.skip_vote import drop
from empiremuse.utils.music.checks import (
    check_voice,
    has_player,
    has_source,
    check_queue_loading,
)
from empiremuse.utils.music.converters import md_link
from empiremuse.utils.music.errors import (
    GenericError,
    NoSource,
)
from empiremuse.utils.music.models import (
    LavalinkPlayer,
    LavalinkTrack,
)
from empiremuse.utils.others import (
    CustomContext,
    queue_track_index,
    pool_command,
)

# O corpo da classe usa estes nomes, então eles precisam existir neste módulo.
from empiremuse.music_cog.shared import (
    case_sensitive_args,
)


def selected_bot_footer(embed: disnake.Embed, bot, main_bot) -> None:
    try:
        if bot.user.id != main_bot.user.id:
            embed.set_footer(text=f"Bot selecionado: {bot.user.display_name}", icon_url=bot.user.display_avatar.url)
    except AttributeError:
        pass


class SkipMixin:
    """Pular, pular para uma música, voltar e votar: quem pode e o efeito são do ``PlayerControlService`` (núcleo 4b); aqui só
    as mensagens."""

    @check_queue_loading()
    @check_voice()
    @pool_command(
        name="skip",
        aliases=["n", "s", "next", "pular"],
        extras={"flags": case_sensitive_args},
        only_voiced=True,
    )
    async def skip_legacy(self, ctx: CustomContext, *, flags: str = ""):
        args, unknown = ctx.command.extras["flags"].parse_known_args(flags.split())

        await self.skip.callback(self=self, inter=ctx, query=" ".join(unknown), case_sensitive=args.casesensitive)

    @check_queue_loading()
    @has_source()
    @check_voice()
    @commands.slash_command(description=localized("cmd.skipto.description"), extras={"only_voiced": True})
    @commands.contexts(guild=True)
    async def skipto(
        self,
        inter: disnake.ApplicationCommandInteraction,
        query: str = commands.Param(
            name=localized("cmd.skipto.opt.name.name"), description=localized("cmd.skipto.opt.name.description")
        ),
        case_sensitive: bool = commands.Param(
            name=localized("cmd.skipto.opt.exact_name.name"),
            default=False,
            description=localized("cmd.skipto.opt.exact_name.description"),
        ),
    ):
        await self.skip.callback(self=self, inter=inter, query=query, case_sensitive=case_sensitive)

    @check_queue_loading()
    @has_player()
    @check_voice()
    @commands.slash_command(description=localized("cmd.skip.description"), extras={"only_voiced": True})
    @commands.contexts(guild=True)
    async def skip(
        self,
        inter: disnake.ApplicationCommandInteraction,
        *,
        query: str = commands.Param(
            name=localized("cmd.skip.opt.name.name"),
            description=localized("cmd.skip.opt.name.description"),
            default=None,
        ),
        play_only: str = commands.Param(
            name=localized("cmd.skip.opt.play_only.name"),
            choices=[disnake.OptionChoice(localized("cmd.skip.opt.play_only.choice.yes"), "yes")],
            description=localized("cmd.skip.opt.play_only.description"),
            default="no",
        ),
        case_sensitive: bool = commands.Param(
            name=localized("cmd.skip.opt.exact_name.name"),
            default=False,
            description=localized("cmd.skip.opt.exact_name.description"),
        ),
    ):
        try:
            bot = inter.music_bot
            guild = inter.music_guild
        except AttributeError:
            bot = inter.bot
            guild = bot.get_guild(inter.guild_id)

        player: LavalinkPlayer = bot.music.players[inter.guild_id]
        seen = seen_track(inter, player)  # a música que a pessoa viu, lida antes de qualquer espera
        reply = Reply(self, inter)

        if query:
            try:
                index = queue_track_index(inter, bot, query, case_sensitive=case_sensitive)[0][0]
            except IndexError:
                raise GenericError(await guild_text(bot, inter.guild, "legacy.queue.no_match_name", query=query))

            track: LavalinkTrack = player.queue[index] if player.queue else player.queue_autoplay[index]

            async def announce_jump(result: Result) -> None:
                await self.announce_jump(reply, bot, guild, player, track)

            result = await control_of(self).queue_jump(
                actor_of(inter),
                track.unique_id,
                expected_track=seen,
                play_only=play_only == "yes",
                announce=announce_jump,
                on_wait=reply.wait,
            )
        else:

            async def announce_skip(result: Result) -> None:
                await self.announce_skip(reply, bot, guild, player, result)

            ui = inter if isinstance(inter, disnake.MessageInteraction) else None
            result = await control_of(self).skip(
                actor_of(inter), expected_track=seen, announce=announce_skip, on_wait=reply.wait, ui=ui
            )

        await finish(inter, player, result)

    async def announce_jump(self, reply: Reply, bot, guild, player: LavalinkPlayer, track: LavalinkTrack):
        inter = reply.inter
        player.set_command_log(emoji="⤵️", text=f"{inter.author.mention} pulou para a música atual.")

        embed = disnake.Embed(
            color=self.bot.get_color(guild.me),
            description=await guild_text(
                bot,
                guild,
                "legacy.skip.to_song",
                user=inter.author.mention,
                link=md_link(track.title, track.uri or track.search_uri, limit=43),
                controller=player.controller_link,
            ),
        )
        selected_bot_footer(embed, bot, self.bot)

        if isinstance(inter, disnake.MessageInteraction) and inter.data.custom_id == "queue_track_selection":
            if reply.deferred:
                await inter.edit_original_response(embed=embed, view=None)
            else:
                await inter.response.edit_message(embed=embed, view=None)
        elif (
            not isinstance(inter, (CustomContext, disnake.ApplicationCommandInteraction))
            and inter.data.custom_id == "musicplayer_queue_dropdown"
        ):
            if not reply.deferred:
                await inter.response.defer()
        else:
            await reply.send(embed)

    async def announce_skip(self, reply: Reply, bot, guild, player: LavalinkPlayer, result: Result):
        inter = reply.inter
        if isinstance(result, Voted):
            await reply.message(vote_lines(player.tr, result, inter.author.mention), emoji="✋")
            return

        if isinstance(inter, disnake.MessageInteraction):
            player.set_command_log(text=f"{inter.author.mention} pulou a música.", emoji="⏭️")
            if not inter.response.is_done():
                try:
                    await inter.response.defer()
                except Exception:
                    pass
            return

        player.set_command_log(emoji="⏭️", text=f"{inter.author.mention} pulou a música.")

        track = result.fields["track"]
        embed = disnake.Embed(
            color=self.bot.get_color(guild.me),
            description=await guild_text(
                bot,
                guild,
                "legacy.skip.song",
                user=inter.author.mention,
                link=md_link(track.title, track.uri or track.search_uri, limit=43),
                controller=player.controller_link,
            ),
        )
        selected_bot_footer(embed, bot, self.bot)
        await reply.send(embed)

    @check_queue_loading()
    @has_player()
    @check_voice()
    @pool_command(name="back", aliases=["b", "voltar"], only_voiced=True)
    async def back_legacy(self, ctx: CustomContext):
        await self.back.callback(self=self, inter=ctx)

    @has_player()
    @check_queue_loading()
    @check_voice()
    @commands.slash_command(description=localized("cmd.back.description"), extras={"only_voiced": True})
    @commands.contexts(guild=True)
    async def back(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
        except AttributeError:
            bot = inter.bot

        player: LavalinkPlayer = bot.music.players[inter.guild_id]
        seen = seen_track(inter, player)
        service, actor, reply = control_of(self), actor_of(inter), Reply(self, inter)
        ui = inter if isinstance(inter, disnake.MessageInteraction) else None

        async def announce(result: Result) -> None:
            await self.announce_back(reply, player, result)

        result = await service.back(actor, expected_track=seen, announce=announce, on_wait=reply.wait, ui=ui)
        if isinstance(result, Refused) and result.code == "radio_confirm_required":
            # o passo só pergunta: quem para a rádio é o serviço, na mesma ação do back
            if not await ask_leave_radio(self.bot.pool, bot, inter, player):
                return
            result = await service.back(
                actor,
                expected_track=seen,
                expected_queue=player.queue.version,  # a confirmação só vale para o player que perguntou
                leave_radio=True,
                announce=announce,
                on_wait=reply.wait,
                ui=ui,
            )

        await finish(inter, player, result, action="back")

    async def announce_back(self, reply: Reply, player: LavalinkPlayer, result: Result):
        inter = reply.inter
        if isinstance(result, Voted):
            await reply.message(vote_lines(player.tr, result, inter.author.mention), emoji="✋")
            return

        if result.fields.get("restart"):
            await reply.message("voltou para o início da música.", emoji="⏪")
            return

        if isinstance(inter, disnake.MessageInteraction):
            player.set_command_log(text=f"{inter.author.mention} voltou para a música atual.", emoji="⏮️")
            if not inter.response.is_done():  # o passo de confirmação do modo rádio pode já ter respondido
                await inter.response.defer()
            return

        t = result.fields["track"]
        txt = [
            "voltou para a música atual.",
            f"⏮️ **⠂{inter.author.mention} voltou para a música:\n╰{md_link(t.title, t.uri or t.search_uri, limit=43)}**",
        ]
        await reply.message(txt, emoji="⏮️", store_embed=True)

    @check_queue_loading()
    @has_source()
    @check_voice()
    @commands.slash_command(description=localized("cmd.voteskip.description"), extras={"only_voiced": True})
    @commands.contexts(guild=True)
    async def voteskip(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
        except AttributeError:
            bot = inter.bot

        player: LavalinkPlayer = bot.music.players[inter.guild_id]
        track = player.current
        if track is None:
            raise NoSource()  # a música acabou entre a checagem e aqui

        tr = player.tr  # o idioma do servidor já carregado: nada espera o banco antes da resposta
        reply = Reply(self, inter)

        async def announce(result: Result) -> None:
            await reply.message(vote_lines(tr, result, inter.author.mention), emoji="✋")

        # o voto vale para a música que a pessoa viu: se ela já mudou, nada é votado na próxima
        result = await control_of(self).vote_skip(
            actor_of(inter), expected_track=track.unique_id, announce=announce, on_wait=reply.wait
        )
        await finish(inter, player, result, op="vote_skip")

    @commands.Cog.listener("on_voice_state_update")
    async def skip_vote_recount(self, member: disnake.Member, before: disnake.VoiceState, after: disnake.VoiceState):
        """Entrar, sair, ensurdecer e voltar a ouvir mudam quem vota e quantos votos bastam."""
        if (before.channel, before.deaf, before.self_deaf) == (after.channel, after.deaf, after.self_deaf):
            return

        player = self.bot.music.players.get(member.guild.id)
        if player is None:
            return
        if before.channel != after.channel or after.deaf or after.self_deaf:
            # vale também com o bot fora da call, quando não há como recontar
            player.votes = drop(player.votes, member.id)
        if before.channel != after.channel:
            player.group_changed()
        await control_of(self).settle(player)

    @commands.Cog.listener("on_wavelink_track_start")
    async def skip_vote_on_start(self, player: LavalinkPlayer):
        """A mesma música recomeçou depois de uma falha: os votos podem ter bastado enquanto nada podia ser pulado. Outra zera a conta."""
        await control_of(self).settle(player)
