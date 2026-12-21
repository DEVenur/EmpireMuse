# -*- coding: utf-8 -*-
import logging
from typing import Union, Optional

import disnake
from disnake.ext import commands

from empiremuse.utils.music.guild_text import guild_text
from empiremuse.i18n import localized
from empiremuse.utils.music.checks import (
    drop_dj,
    check_voice,
    has_player,
    is_dj,
    check_pool_bots,
    check_queue_loading,
)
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
    pool_command,
    CommandArgparse,
)

# O corpo da classe usa estes nomes, então eles precisam existir neste módulo.
from empiremuse.music_cog.shared import (
    remove_mc,
    queue_manipulation_cd,
)
from empiremuse.music_cog.player_control import Reply, actor_of, control_of, finish
from empiremuse.music_cog.queue_clear_steps import _qc_filters, _qc_range, _qc_report
from empiremuse.music_cog.queue_filters import select_tracks
from empiremuse.music_cog.queue_move_steps import _qm_filter_texts, _qm_filters, _qm_move, _qm_range
from empiremuse.music_cog.queue_state import ClearState, MoveState

logger = logging.getLogger(__name__)


class QueueGroupMixin:
    @has_player()
    @check_voice()
    @commands.slash_command(name="queue", extras={"only_voiced": True})
    @commands.contexts(guild=True)
    async def q(self, inter):
        pass

    @has_player()
    @check_voice()
    @pool_command(
        name="shuffle",
        aliases=["sf", "misturar"],
        only_voiced=True,
    )
    async def shuffle_legacy(self, ctx: CustomContext):
        await self.shuffle_.callback(self, inter=ctx)

    @q.sub_command(
        name="shuffle",
        description=localized("cmd.queue.shuffle.description"),
        extras={"only_voiced": True},
    )
    async def shuffle_(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
        except AttributeError:
            bot = inter.bot

        player: LavalinkPlayer = bot.music.players[inter.guild_id]

        reply = Reply(self, inter)
        await finish(inter, player, await control_of(self).queue_shuffle(actor_of(inter), on_wait=reply.wait))

        await reply.message(
            [
                await guild_text(bot, inter.guild, "legacy.queue.shuffle_log"),
                await guild_text(bot, inter.guild, "legacy.queue.shuffle_msg", user=inter.author.mention),
            ],
            emoji="🔀",
        )

    @has_player()
    @check_voice()
    @pool_command(
        name="reverse",
        aliases=["rv", "inverter"],
        only_voiced=True,
        cooldown=queue_manipulation_cd,
        max_concurrency=remove_mc,
    )
    async def reverse_legacy(self, ctx: CustomContext):
        await self.reverse.callback(self=self, inter=ctx)

    @q.sub_command(
        description=localized("cmd.queue.reverse.description"),
        extras={"only_voiced": True},
        cooldown=queue_manipulation_cd,
        max_concurrency=remove_mc,
    )
    async def reverse(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
        except AttributeError:
            bot = inter.bot

        player: LavalinkPlayer = bot.music.players[inter.guild_id]

        reply = Reply(self, inter)
        await finish(inter, player, await control_of(self).queue_reverse(actor_of(inter), on_wait=reply.wait))
        await reply.message(
            txt=[
                await guild_text(bot, inter.guild, "legacy.queue.reverse_log"),
                await guild_text(bot, inter.guild, "legacy.queue.reverse_msg", user=inter.author.mention),
            ],
            emoji="🔄",
        )

    queue_show_mc = commands.MaxConcurrency(1, per=commands.BucketType.member, wait=False)

    @has_player()
    @check_voice()
    @pool_command(
        name="queue",
        aliases=["q", "fila"],
        only_voiced=True,
        max_concurrency=queue_show_mc,
    )
    async def queue_show_legacy(self, ctx: CustomContext):
        await self.display.callback(self=self, inter=ctx)

    @commands.max_concurrency(1, commands.BucketType.member)
    @q.sub_command(description=localized("cmd.queue.display.description"), max_concurrency=queue_show_mc)
    async def display(self, inter: disnake.ApplicationCommandInteraction):
        try:
            bot = inter.music_bot
        except AttributeError:
            bot = inter.bot

        player: LavalinkPlayer = bot.music.players[inter.guild_id]

        if not player.queue and not player.queue_autoplay:
            raise GenericError(await guild_text(bot, inter.guild, "legacy.queue.empty"))

        view = QueueInteraction(bot, inter.author, tr=await inter.bot.pool.i18n.for_guild(inter.guild))
        embed = view.embed

        try:
            if bot.user.id != self.bot.user.id:
                embed.set_footer(text=f"Bot selecionado: {bot.user.display_name}", icon_url=bot.user.display_avatar.url)
        except AttributeError:
            pass

        await inter.response.defer(ephemeral=True)

        kwargs = {"embed": embed, "view": view}

        try:
            func = inter.followup.send
            kwargs["ephemeral"] = True
        except AttributeError:
            try:
                func = inter.edit_original_message
            except AttributeError:
                func = inter.send
                kwargs["ephemeral"] = True

        view.message = await func(**kwargs)

        await view.wait()

    adv_queue_flags = CommandArgparse()

    adv_queue_flags.add_argument(
        "-songtitle",
        "-name",
        "-title",
        "-songname",
        nargs="+",
        help="legacy.flag.songtitle",
        default=[],
    )

    adv_queue_flags.add_argument(
        "-uploader",
        "-author",
        "-artist",
        nargs="+",
        default=[],
        help="legacy.flag.uploader",
    )

    adv_queue_flags.add_argument(
        "-member",
        "-user",
        "-u",
        nargs="+",
        default=[],
        help="legacy.flag.member",
    )

    adv_queue_flags.add_argument(
        "-duplicates", "-dupes", "-duplicate", action="store_true", help="legacy.flag.duplicates"
    )

    adv_queue_flags.add_argument(
        "-playlist",
        "-list",
        "-pl",
        nargs="+",
        default=[],
        help="legacy.flag.playlist",
    )

    adv_queue_flags.add_argument(
        "-minimaltime",
        "-mintime",
        "-min",
        "-minduration",
        "-minduration",
        default=None,
        help="legacy.flag.minimaltime",
    )

    adv_queue_flags.add_argument(
        "-maxduration",
        "-maxtime",
        "-max",
        default=None,
        help="legacy.flag.maxduration",
    )

    adv_queue_flags.add_argument(
        "-amount",
        "-counter",
        "-count",
        "-c",
        type=int,
        default=None,
        help="legacy.flag.amount",
    )

    adv_queue_flags.add_argument(
        "-startposition",
        "-startpos",
        "-start",
        type=int,
        default=0,
        help="legacy.flag.startposition",
    )

    adv_queue_flags.add_argument(
        "-endposition",
        "-endpos",
        "-end",
        type=int,
        default=0,
        help="legacy.flag.endposition",
    )

    adv_queue_flags.add_argument(
        "-absentmembers",
        "-absent",
        "-abs",
        action="store_true",
        help="legacy.flag.absentmembers",
    )

    clear_flags = CommandArgparse(parents=[adv_queue_flags])

    @has_player()
    @check_voice()
    @pool_command(
        name="clear",
        aliases=["limpar"],
        only_voiced=True,
        extras={"flags": clear_flags},
    )
    async def clear_legacy(self, ctx: CustomContext, *, flags: str = ""):
        args, unknown = ctx.command.extras["flags"].parse_known_args(flags.split())

        await self.clear.callback(
            self=self,
            inter=ctx,
            song_name=" ".join(args.songtitle + unknown),
            song_author=" ".join(args.uploader),
            user=await commands.MemberConverter().convert(ctx, " ".join(args.member)) if args.member else None,
            duplicates=args.duplicates,
            playlist=" ".join(args.playlist),
            min_duration=args.minimaltime,
            max_duration=args.maxduration,
            amount=args.amount,
            range_start=args.startposition,
            range_end=args.endposition,
            absent_members=args.absentmembers,
        )

    @check_queue_loading()
    @has_player()
    @check_voice()
    @q.sub_command(
        name="clear",
        description=localized("cmd.queue.clear.description"),
        extras={"only_voiced": True},
    )
    async def clear(
        self,
        inter: disnake.ApplicationCommandInteraction,
        song_name: str = commands.Param(
            name=localized("cmd.queue.clear.opt.name.name"),
            description=localized("cmd.queue.clear.opt.name.description"),
            default=None,
        ),
        song_author: str = commands.Param(
            name=localized("cmd.queue.clear.opt.uploader.name"),
            description=localized("cmd.queue.clear.opt.uploader.description"),
            default=None,
        ),
        user: disnake.Member = commands.Param(
            name=localized("cmd.queue.clear.opt.member.name"),
            description=localized("cmd.queue.clear.opt.member.description"),
            default=None,
        ),
        duplicates: bool = commands.Param(
            name=localized("cmd.queue.clear.opt.duplicates.name"),
            description=localized("cmd.queue.clear.opt.duplicates.description"),
            default=False,
        ),
        playlist: str = commands.Param(
            name=localized("cmd.queue.clear.opt.playlist.name"),
            description=localized("cmd.queue.clear.opt.playlist.description"),
            default=None,
        ),
        min_duration: str = commands.Param(
            name=localized("cmd.queue.clear.opt.min_duration.name"),
            description=localized("cmd.queue.clear.opt.min_duration.description"),
            default=None,
        ),
        max_duration: str = commands.Param(
            name=localized("cmd.queue.clear.opt.max_duration.name"),
            description=localized("cmd.queue.clear.opt.max_duration.description"),
            default=None,
        ),
        amount: int = commands.Param(
            name=localized("cmd.queue.clear.opt.amount.name"),
            description=localized("cmd.queue.clear.opt.amount.description"),
            min_value=0,
            max_value=99,
            default=None,
        ),
        range_start: int = commands.Param(
            name=localized("cmd.queue.clear.opt.range_start.name"),
            description=localized("cmd.queue.clear.opt.range_start.description"),
            min_value=1.0,
            max_value=500.0,
            default=0,
        ),
        range_end: int = commands.Param(
            name=localized("cmd.queue.clear.opt.range_end.name"),
            description=localized("cmd.queue.clear.opt.range_end.description"),
            min_value=1.0,
            max_value=500.0,
            default=0,
        ),
        absent_members: bool = commands.Param(
            name=localized("cmd.queue.clear.opt.absent_members.name"),
            description=localized("cmd.queue.clear.opt.absent_members.description"),
            default=False,
        ),
    ):
        req = ClearState(
            inter=inter,
            song_name=song_name,
            song_author=song_author,
            user=user,
            duplicates=duplicates,
            playlist=playlist,
            min_duration=min_duration,
            max_duration=max_duration,
            amount=amount,
            range_start=range_start,
            range_end=range_end,
            absent_members=absent_members,
        )
        await _qc_filters(self, req)

        reply, chosen = Reply(self, inter), None
        whole = not req.filters and not req.range_start and not req.range_end
        if not whole:
            await _qc_range(self, req)
            req.tracklist = select_tracks(req, req.song_list)
            if not req.tracklist:
                await inter.send(await guild_text(inter.bot, inter.guild, "legacy.queue.none_found"), ephemeral=True)
                return
            chosen = [track.unique_id for track in req.tracklist]

        result = await control_of(self).queue_clear(actor_of(inter), track_ids=chosen, on_wait=reply.wait)
        await finish(inter, req.player, result)

        if whole:
            req.txt = [
                await guild_text(req.inter.bot, req.inter.guild, "legacy.queue.clear_log"),
                await guild_text(
                    req.inter.bot, req.inter.guild, "legacy.queue.clear_msg", user=req.inter.author.mention
                ),
            ]

        else:
            req.tracklist = result.fields["tracks"]
            await _qc_report(self, req)

        try:
            kwargs = {"thumb": req.tracklist[0].thumb}
        except IndexError:
            kwargs = {}

        await reply.message(req.txt, emoji="♻️", **kwargs)

    move_queue_flags = CommandArgparse(parents=[adv_queue_flags])

    move_queue_flags.add_argument("-position", "-pos", help="legacy.flag.position_move", type=int, default=None)

    move_queue_flags.add_argument(
        "-casesensitive",
        "-cs",
        action="store_true",
        help="legacy.flag.casesensitive",
    )

    @check_queue_loading()
    @has_player()
    @check_voice()
    @pool_command(
        name="move",
        aliases=["mv", "mover"],
        only_voiced=True,
        extras={"flags": move_queue_flags},
        cooldown=queue_manipulation_cd,
        max_concurrency=remove_mc,
    )
    async def move_legacy(self, ctx: CustomContext, position: Optional[int] = None, *, flags: str = ""):
        args, unknown = ctx.command.extras["flags"].parse_known_args(flags.split())

        if args.position:
            if position:
                unknown.insert(0, str(position))
            position = args.position

        if position is None:
            position = 1

        await self.do_move(
            inter=ctx,
            position=position,
            song_name=" ".join(unknown + args.songtitle),
            song_author=" ".join(args.uploader),
            user=await commands.MemberConverter().convert(ctx, " ".join(args.member)) if args.member else None,
            duplicates=args.duplicates,
            playlist=" ".join(args.playlist),
            min_duration=args.minimaltime,
            max_duration=args.maxduration,
            amount=args.amount,
            range_start=args.startposition,
            range_end=args.endposition,
            absent_members=args.absentmembers,
        )

    @check_queue_loading()
    @has_player()
    @check_voice()
    @commands.slash_command(
        name="move",
        description=localized("cmd.move.description"),
        extras={"only_voiced": True},
        cooldown=queue_manipulation_cd,
        max_concurrency=remove_mc,
    )
    @commands.contexts(guild=True)
    async def move(
        self,
        inter: disnake.ApplicationCommandInteraction,
        song_name: str = commands.Param(
            name=localized("cmd.move.opt.name.name"),
            description=localized("cmd.move.opt.name.description"),
            default=None,
        ),
        position: int = commands.Param(
            name=localized("cmd.move.opt.position.name"),
            description=localized("cmd.move.opt.position.description"),
            min_value=1,
            max_value=900,
            default=1,
        ),
        song_author: str = commands.Param(
            name=localized("cmd.move.opt.uploader.name"),
            description=localized("cmd.move.opt.uploader.description"),
            default=None,
        ),
        user: disnake.Member = commands.Param(
            name=localized("cmd.move.opt.member.name"),
            description=localized("cmd.move.opt.member.description"),
            default=None,
        ),
        duplicates: bool = commands.Param(
            name=localized("cmd.move.opt.duplicates.name"),
            description=localized("cmd.move.opt.duplicates.description"),
            default=False,
        ),
        playlist: str = commands.Param(
            name=localized("cmd.move.opt.playlist.name"),
            description=localized("cmd.move.opt.playlist.description"),
            default=None,
        ),
        min_duration: str = commands.Param(
            name=localized("cmd.move.opt.min_duration.name"),
            description=localized("cmd.move.opt.min_duration.description"),
            default=None,
        ),
        max_duration: str = commands.Param(
            name=localized("cmd.move.opt.max_duration.name"),
            description=localized("cmd.move.opt.max_duration.description"),
            default=None,
        ),
        amount: int = commands.Param(
            name=localized("cmd.move.opt.amount.name"),
            description=localized("cmd.move.opt.amount.description"),
            min_value=0,
            max_value=99,
            default=None,
        ),
        range_start: int = commands.Param(
            name=localized("cmd.move.opt.range_start.name"),
            description=localized("cmd.move.opt.range_start.description"),
            min_value=1.0,
            max_value=500.0,
            default=0,
        ),
        range_end: int = commands.Param(
            name=localized("cmd.move.opt.range_end.name"),
            description=localized("cmd.move.opt.range_end.description"),
            min_value=1.0,
            max_value=500.0,
            default=0,
        ),
        absent_members: bool = commands.Param(
            name=localized("cmd.move.opt.absent_members.name"),
            description=localized("cmd.move.opt.absent_members.description"),
            default=False,
        ),
    ):
        await self.do_move(
            inter=inter,
            position=position,
            song_name=song_name,
            song_author=song_author,
            user=user,
            duplicates=duplicates,
            playlist=playlist,
            min_duration=min_duration,
            max_duration=max_duration,
            amount=amount,
            range_start=range_start,
            range_end=range_end,
            absent_members=absent_members,
        )

    async def do_move(
        self,
        inter: Union[disnake.ApplicationCommandInteraction, CustomContext],
        position: int = 1,
        song_name: str = None,
        song_author: str = None,
        user: disnake.Member = None,
        duplicates: bool = False,
        playlist: str = None,
        min_duration: str = None,
        max_duration: str = None,
        amount: int = None,
        range_start: int = 0,
        range_end: int = 0,
        absent_members: bool = False,
        case_sensitive=False,
    ):
        req = MoveState(
            inter=inter,
            position=position,
            song_name=song_name,
            song_author=song_author,
            user=user,
            duplicates=duplicates,
            playlist=playlist,
            min_duration=min_duration,
            max_duration=max_duration,
            amount=amount,
            range_start=range_start,
            range_end=range_end,
            absent_members=absent_members,
            case_sensitive=case_sensitive,
        )
        await _qm_filters(self, req)

        await _qm_range(self, req)

        if not req.tracklist:
            req.tracklist = select_tracks(req, req.song_list)

        if not req.tracklist:
            raise GenericError(await guild_text(inter.bot, inter.guild, "legacy.queue.no_filter_match"))

        req.reply = Reply(self, inter)
        result = await control_of(self).queue_move(
            actor_of(inter),
            [track.unique_id for track in req.tracklist],
            position=req.position,
            on_wait=req.reply.wait,
        )
        await finish(inter, req.player, result)
        req.tracklist = result.fields["tracks"]

        await _qm_filter_texts(self, req)

        await _qm_move(self, req)

    @move.autocomplete("playlist")
    @clear.autocomplete("playlist")
    async def queue_playlist(self, inter: disnake.Interaction, query: str):
        try:
            if not inter.author.voice:
                return
        except Exception:
            pass

        if not self.bot.bot_ready or not self.bot.is_ready():
            return [query]

        try:
            await check_pool_bots(inter, only_voiced=True)
            bot = inter.music_bot
        except Exception:
            logger.exception("Falha em queue_playlist")
            return

        try:
            player = bot.music.players[inter.guild_id]
        except KeyError:
            return

        return list(
            set(
                [
                    track.playlist_name
                    for track in player.queue
                    if track.playlist_name and query.lower() in track.playlist_name.lower()
                ]
            )
        )[:20]

    @move.autocomplete("uploader")
    @clear.autocomplete("uploader")
    async def queue_author(self, inter: disnake.Interaction, query: str):
        if not self.bot.bot_ready or not self.bot.is_ready():
            return [query]

        try:
            await check_pool_bots(inter, only_voiced=True)
            bot = inter.music_bot
        except Exception:
            return

        if not inter.author.voice:
            return

        try:
            player = bot.music.players[inter.guild_id]
        except KeyError:
            return

        if not query:
            return list(set([track.authors_string for track in player.queue]))[:20]
        else:
            return list(
                set([track.authors_string for track in player.queue if query.lower() in track.authors_string.lower()])
            )[:20]
