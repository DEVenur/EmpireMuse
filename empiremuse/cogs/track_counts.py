"""As mais tocadas (contrato do player, I8): o que tira da conta a faixa que está tocando, e o comando do dono que esconde uma música.

A contagem e a lista são de ``pool.track_counts``; aqui só chegam os eventos do Discord e o comando ``maistocadas`` (só prefixo, só dono).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import disnake
from disnake.ext import commands

from empiremuse import wavelink
from empiremuse.rules.i18n import fit
from empiremuse.utils.music.errors import PoolException
from empiremuse.utils.owner_gate import admin_owner_only
from empiremuse.utils.track_counts import CountsUnavailable, TrackCounts, hidden_target

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore, CustomContext

HIDE, SHOW = frozenset({"esconder", "hide"}), frozenset({"mostrar", "show"})
LISTED_MAX = 20
MESSAGE_MAX = 2000


def _listening(state: disnake.VoiceState, call: object) -> bool:
    """Na call do bot e sem estar ensurdecida, por ela mesma ou pelo servidor."""
    channel = getattr(state, "channel", None)
    deafened = getattr(state, "deaf", False) or getattr(state, "self_deaf", False)
    return call is not None and channel is not None and channel == call and not deafened


class TrackCountsCog(commands.Cog, name="TrackCounts"):
    def __init__(self, bot: BotCore) -> None:
        self.bot = bot

    @property
    def counts(self) -> TrackCounts:
        assert self.bot.pool.track_counts is not None  # criado com o pool, antes de qualquer bot
        return self.bot.pool.track_counts

    # ------------------------------------------------------------------ a call e o nó no meio da faixa

    @commands.Cog.listener("on_guild_channel_update")
    async def call_permissions_changed(self, before: disnake.abc.GuildChannel, after: disnake.abc.GuildChannel) -> None:
        voice = after.guild.me.voice
        if voice and voice.channel and voice.channel.id == after.id and before.overwrites != after.overwrites:
            self.counts.call_changed(self.bot, after.guild.id)

    @commands.Cog.listener("on_guild_role_update")
    async def everyone_changed(self, before: disnake.Role, after: disnake.Role) -> None:
        if after.is_default() and before.permissions != after.permissions:
            self.counts.call_changed(self.bot, after.guild.id)

    @commands.Cog.listener("on_voice_state_update")
    async def changed_call(self, member: disnake.Member, before: disnake.VoiceState, after: disnake.VoiceState) -> None:
        """Lê ``before`` e ``after``, não só o cache: quando o evento chega, ele pode já mostrar a volta (o bot desmutado, a pessoa de volta)."""
        if member.id == self.bot.user.id:
            if before.channel != after.channel or getattr(after, "mute", False) or getattr(after, "suppress", False):
                self.counts.call_changed(self.bot, member.guild.id)
                return
            self.counts.listeners_changed(self.bot, member.guild.id)
            return
        call = getattr(member.guild.me.voice, "channel", None)
        stopped = not getattr(member, "bot", False) and _listening(before, call) and not _listening(after, call)
        self.counts.listeners_changed(self.bot, member.guild.id, stopped=member.id if stopped else None)

    @commands.Cog.listener("on_guild_unavailable")
    async def guild_lost(self, guild: disnake.Guild) -> None:
        self.counts.call_changed(self.bot, guild.id)

    @commands.Cog.listener("on_shard_disconnect")
    async def shard_lost(self, shard_id: int) -> None:
        self.counts.shard_lost(self.bot, shard_id)

    @commands.Cog.listener("on_wavelink_node_connection_closed")
    async def node_lost(self, node: wavelink.Node) -> None:
        self.counts.node_lost(self.bot, node)

    # ------------------------------------------------------------------ o comando do dono

    async def cog_check(self, ctx: CustomContext) -> bool:
        """Todo bot carrega este cog: só o principal responde, e os reservas saem em silêncio, como no ``hardreset``."""
        if self.bot.pool.servers.main_bot() is not self.bot:
            raise PoolException("maistocadas: só o bot principal responde")
        return True

    @admin_owner_only()
    @commands.command(
        name="maistocadas",
        aliases=["mostplayed"],
        hidden=True,
        description="Esconde uma música das mais tocadas (só dono).",
    )
    async def most_played(self, ctx: CustomContext, action: str = "", *, target: str = "") -> None:
        tr = await self.bot.pool.i18n.for_guild(ctx.guild)
        action = action.casefold()
        try:
            text = await (self._change(tr, action in HIDE, target) if action in HIDE | SHOW else self._listed(tr))
        except CountsUnavailable:
            text = tr("most_played.failed")
        await ctx.send(fit(text, MESSAGE_MAX), allowed_mentions=disnake.AllowedMentions.none())

    async def _change(self, tr, hide: bool, target: str) -> str:
        song = hidden_target(target)
        if song is None:
            return tr("most_played.bad_target")
        if hide:
            await self.counts.hide(song)
            return tr("most_played.hidden", key=song.key)
        return tr("most_played.shown" if await self.counts.show(song.key) else "most_played.not_hidden", key=song.key)

    async def _listed(self, tr) -> str:
        hidden = await self.counts.hidden()
        state = tr("most_played.on" if self.counts.enabled else "most_played.off")
        lines = [f"- `{song.key}`" + (f" <{song.url}>" if song.url else "") for song in hidden[:LISTED_MAX]]
        return "\n".join([tr("most_played.help", state=state, count=len(hidden)), *lines])


def setup(bot: BotCore) -> None:
    bot.add_cog(TrackCountsCog(bot))
