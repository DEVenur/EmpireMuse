"""A votação da música atual lida da call do bot que toca (``rules/skip_vote`` faz a conta)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Optional

from empiremuse.player.call import bot_channel
from empiremuse.rules.skip_vote import Listener


def _deafened(member: Any) -> bool:
    voice = getattr(member, "voice", None)
    return voice is None or bool(voice.self_deaf or voice.deaf)


def call_listeners(player: Any) -> Optional[list[Listener]]:
    """As pessoas na call, lidas agora do cache do bot que toca; ``None`` se não dá para contar: ele está fora de uma call
    (caiu e vai voltar) ou o shard do servidor caiu e o cache pode estar velho."""
    if not player.bot.gateway_up(player.guild_id):
        return None
    channel = bot_channel(player.bot, player.guild_id)
    if channel is None:
        return None
    return [Listener(m.id, deafened=_deafened(m)) for m in channel.members if not m.bot]


def leave_repeat(player: Any, track_id: str) -> bool:
    """A música votada não se repete mais (nem pela repetição do player, nem pelas voltas dela). ``False`` se ela já não é a atual."""
    track = player.current
    if track is None or track.unique_id != track_id or player.is_closing:
        return False
    if player.loop == "current":
        player.loop = False
    track.info["extra"]["track_loops"] = 0
    return True


def repeat_undo(player: Any, track_id: str) -> Callable[[], None]:
    """Pedida antes de ``leave_repeat``: repõe a repetição tirada, se a música ainda toca e ninguém a mudou depois."""
    track = player.current
    if track is None or track.unique_id != track_id:
        return lambda: None
    revision = getattr(player, "repeat_revision", 0)
    looping, loops = player.loop == "current", track.info["extra"].get("track_loops", 0)

    def undo() -> None:
        if player.current is not track or player.is_closing:
            return
        if looping and player.loop is False:
            player.loop = "current"
        if loops and revision == getattr(player, "repeat_revision", 0) and not track.info["extra"].get("track_loops"):
            track.info["extra"]["track_loops"] = loops

    return undo


def nothing_before(player: Any) -> bool:
    """O ``back`` não tem para onde voltar: ele recomeça a música atual."""
    return not len(player.queue) and (player.keep_connected or not len(player.played))


def back_target(player: Any) -> Any:
    """A música para a qual o ``back`` volta."""
    if player.played:
        return player.played[-1]
    return player.queue[-1] if player.queue else None
