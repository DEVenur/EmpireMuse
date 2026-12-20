"""A votação da música atual lida da call do bot que toca (``rules/skip_vote`` faz a conta)."""

from __future__ import annotations

from typing import Any, Optional

from empiremuse.rules.skip_vote import Listener
from empiremuse.utils.radio.jukebox_radio import voter_ok


def call_listeners(player: Any) -> Optional[list[Listener]]:
    """As pessoas na call, pelo cache do bot que toca; ``None`` se ele está fora de uma call (caiu e vai voltar)."""
    channel = getattr(getattr(player.guild.me, "voice", None), "channel", None)
    if channel is None:
        return None
    return [Listener(m.id, deafened=not voter_ok(m, player)) for m in channel.members if not m.bot]


def leave_repeat(player: Any, track_id: str) -> bool:
    """A música votada não se repete mais (nem pela repetição do player, nem pelas voltas dela). ``False`` se ela já não é a atual."""
    track = player.current
    if track is None or track.unique_id != track_id or player.is_closing:
        return False
    if player.loop == "current":
        player.loop = False
    track.info["extra"]["track_loops"] = 0
    return True


def nothing_before(player: Any) -> bool:
    """O ``back`` não tem para onde voltar: ele recomeça a música atual."""
    return not len(player.queue) and (player.keep_connected or not len(player.played))


def back_target(player: Any) -> Any:
    """A música para a qual o ``back`` volta."""
    if player.played:
        return player.played[-1]
    return player.queue[-1] if player.queue else None
