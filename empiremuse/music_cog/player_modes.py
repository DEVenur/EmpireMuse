# -*- coding: utf-8 -*-

import disnake
from disnake.ext import commands

from empiremuse.i18n import localized
from empiremuse.music_cog.player_control import Reply, actor_of, control_of, finish
from empiremuse.player.results import Result
from empiremuse.utils.music.jukebox_ui import server_station_md
from empiremuse.utils.music.checks import (
    accept_dj,
    announce_dj,
    check_voice,
    has_player,
    is_dj,
    promote_dj,
)
from empiremuse.utils.music.models import (
    LavalinkPlayer,
)
from empiremuse.utils.others import (
    CustomContext,
    pool_command,
)

# O corpo da classe usa estes nomes, então eles precisam existir neste módulo.


class PlayerModesMixin:
    restrict_cd = commands.CooldownMapping.from_cooldown(2, 7, commands.BucketType.member)

    restrict_mc = commands.MaxConcurrency(1, per=commands.BucketType.member, wait=False)

    @is_dj()
    @has_player()
    @check_voice()
    @pool_command(
        name="restrictmode",
        aliases=["rstc", "restrito"],
        only_voiced=True,
        cooldown=restrict_cd,
        max_concurrency=restrict_mc,
    )
    async def restrict_mode_legacy(self, ctx: CustomContext):
        await self.restrict_mode.callback(self=self, inter=ctx)

    @is_dj()
    @has_player()
    @check_voice()
    @commands.slash_command(
        description=localized("cmd.restrict_mode.description"),
        extras={"only_voiced": True},
        cooldown=restrict_cd,
        max_concurrency=restrict_mc,
    )
    @commands.contexts(guild=True)
    async def restrict_mode(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
        except AttributeError:
            bot = inter.bot

        player: LavalinkPlayer = bot.music.players[inter.guild_id]

        player.restrict_mode = not player.restrict_mode
        granted = promote_dj(inter)  # antes da resposta: se ela falhar, quem ligou o modo ainda o desliga

        msg = ["ativou", "🔐"] if player.restrict_mode else ["desativou", "🔓"]

        text = [
            f"{msg[0]} o modo restrito de comandos do player (que requer DJ/Staff).",
            f"{msg[1]} **⠂{inter.author.mention} {msg[0]} o modo restrito de comandos do player (que requer DJ/Staff).**",
        ]

        await self.interaction_message(inter, text, emoji=msg[1])
        await announce_dj(granted)

    @has_player()
    @check_voice()
    @pool_command(name="autoplay", aliases=["ap"], only_voiced=True)
    async def autoplay_legacy(self, ctx: CustomContext):
        await self.autoplay.callback(self=self, inter=ctx)

    @has_player()
    @check_voice()
    @commands.slash_command(
        name="autoplay",
        description=localized("cmd.autoplay.description"),
        extras={"only_voiced": True},
    )
    @commands.contexts(guild=True)
    async def autoplay(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
        except AttributeError:
            bot = inter.bot

        player: LavalinkPlayer = bot.music.players[inter.guild_id]

        reply = Reply(self, inter)

        async def announce(result: Result) -> None:
            await self.announce_autoplay(reply, player, result)

        # só estar na call, sem a regra de DJ; o intervalo e uma ação por vez são do serviço
        result = await control_of(self).autoplay(actor_of(inter), announce=announce, on_wait=reply.wait)
        await finish(inter, player, result)
        # a resposta saiu antes da mudança: o botão clicado mostra o estado novo já, sem esperar o ciclo do player
        await player.update_message(force=isinstance(inter, disnake.MessageInteraction))

    @commands.Cog.listener("on_slash_command_completion")
    @commands.Cog.listener("on_command_completion")
    async def accept_dj_after_command(self, source):
        """A promoção a DJ de quem age numa call sem DJ só vale depois que o comando terminou sem erro."""
        await accept_dj(source, by_command=True)

    async def announce_autoplay(self, reply: Reply, player: LavalinkPlayer, result: Result):
        inter = reply.inter
        if (name := result.fields.get("station")) is not None:
            # com a estação da Jukebox ligada o botão é "📻 Estação: {nome}" e desliga a estação (S → M, A5); o autoplay fica como estava
            station = server_station_md(name)
            await reply.message(
                [
                    player.tr("jukebox.station.off_log", station=station),
                    player.tr("jukebox.station.off", member=inter.author.mention, station=station),
                ],
                emoji="📻",
            )
            return

        msg = ["ativou", "🔄"] if result.fields["autoplay"] else ["desativou", "❌"]

        text = [
            f"{msg[0]} a reprodução automática.",
            f"{msg[1]} **⠂{inter.author.mention} {msg[0]} a reprodução automática.**",
        ]

        if player.current:
            await reply.message(text, emoji=msg[1])
            return

        await reply.message(text)
