"""Os comandos e botões do player diante do ``PlayerControlService``: quem age (``Actor``), as respostas de voto e a recusa
transformada no erro que o comando já mostrava. Nada aqui decide quem pode: isso é do serviço (tabela I1b do contrato)."""

from __future__ import annotations

from typing import Any, Callable, Optional

import disnake
from disnake.ext import commands

from empiremuse.player.call import bot_channel
from empiremuse.player.results import Actor, Done, Refused, Result, Voted
from empiremuse.player.service import track_id_of
from empiremuse.utils.music.checks import get_available_bots_info, post_dj_added
from empiremuse.utils.music.converters import time_format
from empiremuse.utils.music.errors import DiffVoiceChannel, GenericError, NoPlayer, NoSource, NoVoice, NotDJorStaff

Translate = Callable[..., str]

VOTE_LINES = {
    "skip": ("legacy.skip.voted_log", "legacy.skip.voted"),
    "back": ("legacy.skip.voted_back_log", "legacy.skip.voted_back"),
    "stop": ("legacy.skip.voted_stop_log", "legacy.skip.voted_stop"),
}
ALREADY_VOTED = {
    "skip": "legacy.skip.already_voted",
    "back": "legacy.skip.already_voted_back",
    "stop": "legacy.skip.already_voted_stop",
}
VOTE_PASSED = {
    "skip": "legacy.skip.vote_passed",
    "back": "legacy.skip.vote_passed_back",
    "stop": "legacy.skip.vote_passed_stop",
}
UNCHANGED = {
    "already_paused": "playback.pause.already",
    "not_paused": "playback.resume.not_paused",
    "loop_active": "playback.loop.already_active",
    "queue_empty": "legacy.queue.empty",
    "queue_shuffle_min": "legacy.queue.shuffle_min",
    "queue_reverse_min": "legacy.queue.reverse_min",
    "dj_limit": "player.control.dj_limit",
    "already_requested": "player.requests.already",
}
NO_ROOM = {
    "own_requests": "player.requests.own_limit",
    "requests": "player.requests.limit",
    "queue_cap": "player.queue.cap",
}
SIMPLE = {
    "no_free_bot": "player.there_are_no_bots_available",
    "not_seekable": "playback.seek.livestream",
    "radio_active": "jukebox.radio.loop_refused",
    "out_of_range": "playback.volume.out_of_range",
    "track_changed": "player.control.track_changed",
    "queue_changed": "player.control.queue_changed",
    "undo_expired": "player.control.undo_expired",
    "bot_unavailable": "player.control.bot_unavailable",
    "not_found": "player.requests.gone",
}


def actor_of(inter: Any) -> Actor:
    """Quem age, com o bot que o comando já resolveu no servidor: com dois bots na mesma call, vale o da mensagem apertada."""
    surface = "button" if isinstance(inter, disnake.MessageInteraction) else "command"
    bot = getattr(inter, "music_bot", None) or inter.bot
    return Actor(inter.author.id, surface, inter.guild_id, bot.user.id)


def remember_seen(bot: Any, inter: Any) -> None:
    """O clique num botão acabou de chegar: guarda a música de cada player do servidor antes de qualquer espera (configuração do painel,
    checagens). O clique entregue a outro bot do pool mantém a primeira leitura."""
    if getattr(inter, "seen_tracks", None) is None:
        inter.seen_tracks = {
            b.user.id: track_id_of(b.music.players.get(inter.guild_id)) for b in bot.pool.get_all_bots() if b.user
        }


def seen_track(inter: Any, player: Any) -> Optional[str]:
    """A música que a pessoa viu ao pedir (o ``expected_track``): a do clique, ou a de agora num comando que acabou de começar."""
    now = track_id_of(player)
    return (getattr(inter, "seen_tracks", None) or {}).get(player.bot.user.id, now)


class Reply:
    """A resposta de um comando ou botão que pode esperar outra ação do player: ``wait`` (o ``on_wait`` do serviço) adia a resposta, e
    ela então edita a adiada. Com o lock livre nada muda; o prefixo não tem prazo de 3 s."""

    def __init__(self, cog: Any, inter: Any, *, ephemeral: Optional[bool] = None) -> None:
        self.cog, self.inter, self.ephemeral = cog, inter, ephemeral
        self.deferred = False

    async def wait(self) -> None:
        if not isinstance(self.inter, disnake.Interaction) or self.inter.response.is_done():
            return
        if isinstance(self.inter, disnake.MessageInteraction):
            await self.inter.response.defer()
        else:
            hidden = await self._hidden()
            await self.inter.response.defer(ephemeral=hidden)
            self.inter.player_deferred_publicly = not hidden
        self.deferred = True

    async def _hidden(self) -> bool:
        return bool(await self.cog.is_jukebox_channel(self.inter)) if self.ephemeral is None else self.ephemeral

    async def message(self, txt: Any, **kwargs: Any) -> None:
        if self.deferred and isinstance(self.inter, disnake.MessageInteraction):
            kwargs["force"] = True  # um clique adiado não redesenha o player pela resposta
        await self.cog.interaction_message(self.inter, txt, defered=self.deferred, **kwargs)

    async def send(self, embed: disnake.Embed) -> None:
        if self.deferred:
            await self.inter.edit_original_response(embed=embed)
        else:
            await self.inter.send(embed=embed, ephemeral=await self._hidden())


def control_of(cog: Any) -> Any:
    return cog.bot.pool.player_control


def vote_lines(tr: Translate, voted: Voted, mention: str) -> list[str]:
    log_key, key = VOTE_LINES[voted.action]
    count = {"votes": voted.votes, "needed": voted.needed}
    return [tr(log_key, **count), tr(key, user=mention, **count)]


def placement_note(tr: Translate, done: Done, player: Any, *, asked: bool = False) -> str:
    """O que a pessoa precisa saber de onde a música entrou: ``asked`` = ela pediu para tocar já ou numa posição, que é só do DJ."""
    notes = []
    if not done.fields["added"]:
        notes.append(tr("player.control.already_queued"))
    elif asked and done.fields["placed"] == "queue" and player.current is not None:
        notes.append(tr("player.control.placed_at_end"))
    if "cap" in done.fields:
        notes.append(tr("player.control.queue_cap", count=done.fields["added"], limit=done.fields["cap"]))
    elif done.fields["skipped"]:
        notes.append(tr("player.control.queue_skipped", count=done.fields["skipped"]))
    return "".join(f"\n-# {note}" for note in notes)


def _busy(tr: Translate, reason: Optional[str]) -> Exception:
    if reason == "loading":
        return GenericError(tr("legacy.checks.queue_loading"))
    if reason == "vote_running":
        return GenericError(tr("jukebox.radio.vote.running"))
    if reason == "in_flight":
        return commands.MaxConcurrencyReached(1, commands.BucketType.member)
    return GenericError(tr("player.control.busy"))


def _cooldown(tr: Translate, fields: dict, mention: str) -> Exception:
    retry = fields.get("retry_after", 1)
    if fields.get("reason") == "youtube":
        return GenericError(
            tr("legacy.checks.youtube_cooldown", user=mention, time=time_format(retry * 1000, use_names=True))
        )
    cooldown = commands.Cooldown(fields.get("rate", 1), fields.get("per", 1))
    return commands.CommandOnCooldown(cooldown, retry, commands.BucketType.member)


def _restricted(tr: Translate, inter: Any) -> Exception:
    """A mesma recusa do modo restrito de hoje, com os outros bots livres para chamar."""
    if not hasattr(inter, "bot"):  # sem comando, ou um pedido digitado no canal da Jukebox
        return GenericError(tr("legacy.checks.restrict_mode"))
    txt, components = get_available_bots_info(inter.bot.pool, inter.guild_id, inter.author)
    return GenericError(tr("legacy.checks.restrict_mode") + txt, components=components)


def refusal(tr: Translate, refused: Refused, *, action: str = "skip", op: str = "", inter: Any = None) -> Exception:
    """O erro que o comando mostrava para cada recusa do serviço (o tratador de erros escreve o texto)."""
    code, fields = refused.code, refused.fields
    reason = fields.get("reason")
    mention = inter.author.mention if inter is not None else ""
    if code == "no_player" and reason == "reconnecting":
        return GenericError(tr("legacy.skip.reconnecting"))
    if op == "vote_skip" and code in ("no_player", "bot_unavailable"):
        return GenericError(tr("legacy.skip.reconnecting"))  # o /voteskip já dizia isso com o bot fora da call
    if code == "not_in_voice":
        return NoVoice()
    if code == "no_player":
        return NoPlayer()
    if code in ("other_call", "ambiguous_call"):
        return DiffVoiceChannel()
    if code == "nothing_playing":
        return GenericError(tr("legacy.queue.no_played")) if reason == "no_previous" else NoSource()
    if code == "forbidden" and reason == "not_eligible":
        return GenericError(tr("jukebox.radio.vote.not_eligible"))
    if code == "forbidden" and reason == "restricted":
        return _restricted(tr, inter)
    if code == "forbidden":
        return NotDJorStaff()
    if code == "busy":
        return _busy(tr, reason)
    if code == "stage_locked":
        remaining = fields.get("retry_after", 1)
        return GenericError(tr("legacy.checks.status_lock", time=time_format(remaining * 1000, use_names=True)))
    if code == "cooldown":
        return _cooldown(tr, fields, mention)
    if code == "already_voted":
        return GenericError(tr(VOTE_PASSED[action] if reason == "closed" else ALREADY_VOTED[action]))
    if code == "unchanged" and reason in UNCHANGED:
        return GenericError(tr(UNCHANGED[reason], limit=fields.get("limit", 0)))
    if code == "queue_full":
        return GenericError(tr(NO_ROOM.get(reason or "", "legacy.play.queue_full"), count=fields.get("limit", 0)))
    if code == "radio_active" and reason == "discarded":
        return GenericError(tr("jukebox.radio.discarded"))
    if code == "queue_changed" and reason == "vote_needed":
        return GenericError(tr("player.control.stop_needs_vote"))
    if code in SIMPLE:
        return GenericError(tr(SIMPLE[code]))
    return GenericError(tr("player.control.refused"))


async def finish(inter: Any, player: Any, result: Result, *, action: str = "skip", op: str = "") -> None:
    """Depois do serviço: a recusa vira o erro de hoje; quem entrou na lista de DJ (call sem DJ) ganha o aviso de hoje."""
    if isinstance(result, Refused):
        raise refusal(player.tr, result, action=action, op=op, inter=inter)
    if isinstance(result, Done) and result.dj_granted:
        await post_dj_granted(inter, player)


async def post_dj_granted(inter: Any, player: Any) -> None:
    try:
        bot = inter.music_bot
        channel = bot.get_channel(inter.channel.id)
    except AttributeError:
        channel = inter.channel
    await post_dj_added(player, channel, inter.author, getattr(bot_channel(player.bot, player.guild_id), "id", 0))
