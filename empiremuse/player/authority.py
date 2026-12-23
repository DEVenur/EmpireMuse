"""Quem pode o quê no player: a regra de DJ (núcleo 2b) e quem termina a música ou mexe nela por outras pessoas (núcleo 4b).

Regra pura: quem chama lê o membro, o player e o servidor uma vez (``Standing``) e recebe a decisão. Nada aqui promove, envia ou
levanta. Vale para todo lugar que controla o player (comando, botão, painel e Activity), com ou sem o modo restrito.
"""

from __future__ import annotations

from enum import StrEnum
from typing import NamedTuple, Optional

from empiremuse.player.results import Refused
from empiremuse.rules.radio_mode import Actor as RadioActor
from empiremuse.rules.radio_mode import Decision, PlayerState, Target, gate

END_GUARD_MS = 30_000  # avançar para menos que isso do fim é terminar a música


class Door(StrEnum):
    DIRECT = "direct"
    VOTE = "vote"
    FORBID = "forbid"


class EndAction(StrEnum):
    SKIP = "skip"
    BACK = "back"
    STOP = "stop"
    JUMP = "jump"


class Standing(NamedTuple):
    """O que o membro é neste player, lido do cache do bot que toca.

    ``staff``: administrador, gerenciar servidor ou gerenciar canais. ``move_members``: na call do bot. ``dj_role``: um cargo DJ do
    servidor. ``named``: está em ``player.named_dj`` (``/add_dj``). ``creator``: começou o player. ``auto_dj``: está em ``player.dj``
    (a promoção automática). ``requester``: pediu a música atual. ``restricted``: o player está no modo restrito.
    """

    staff: bool = False
    move_members: bool = False
    dj_role: bool = False
    named: bool = False
    creator: bool = False
    auto_dj: bool = False
    requester: bool = False
    restricted: bool = False


class Power(NamedTuple):
    allowed: bool
    would_promote: bool


def real_dj(standing: Standing) -> bool:
    """DJ de verdade: nunca quem começou o player nem a lista automática."""
    return standing.staff or standing.move_members or standing.dj_role or standing.named


def may_name_dj(standing: Standing) -> bool:
    """Quem nomeia ou tira DJs (``/add_dj`` e ``/remove_dj``): staff, mover membros ou o cargo DJ. Nem quem foi nomeado nem quem
    começou o player nomeiam outros."""
    return standing.staff or standing.move_members or standing.dj_role


def control_power(standing: Standing, *, call_has_dj: bool) -> Power:
    """A regra de DJ: fora do modo restrito, todos na call passam. ``would_promote``: ninguém na call tem poder de DJ, então quem
    agir entra em ``player.dj``, mas só depois de uma ação aceita (quem só lê nunca é promovido)."""
    if real_dj(standing) or standing.creator or standing.auto_dj:
        return Power(True, False)
    if standing.restricted:
        return Power(False, False)
    return Power(True, not call_has_dj)


def end_door(action: EndAction, standing: Standing, *, others_in_queue: bool) -> Door:
    """Terminar a música atual (ou escolher a que toca agora). ``others_in_queue``: a fila tem música pedida por outra pessoa
    (as sugestões do autoplay e da estação não contam)."""
    if real_dj(standing):
        return Door.DIRECT
    if action is EndAction.JUMP:
        return Door.FORBID
    if standing.requester and action is EndAction.SKIP:
        return Door.DIRECT
    # no modo restrito parar é do DJ: quem pediu a música não é o bastante, e a votação continua aberta
    if standing.requester and action is EndAction.STOP and not (others_in_queue or standing.restricted):
        return Door.DIRECT
    return Door.VOTE


def radio_back(standing: Standing, door: Door, *, playing: bool, queued: bool, leave_radio: bool) -> Optional[Refused]:
    """O ``back`` no modo rádio, depois de ``end_door``: o DJ de verdade confirma antes (``leave_radio``); quem a porta da rádio nega
    (modo restrito) é recusado; os outros votam sem confirmação e a rádio toca até a votação passar."""
    if door is Door.DIRECT:
        return None if leave_radio else Refused("radio_confirm_required")
    state = PlayerState(playing=playing, queued=queued, radio=True)
    decision = gate(RadioActor(is_dj=standing.creator, restricted=standing.restricted), state, Target.LEAVE)
    return Refused("forbidden", {"reason": "restricted"}) if decision.decision is Decision.DENY else None


def near_end(position_ms: int, duration_ms: int) -> bool:
    return duration_ms - position_ms < END_GUARD_MS


def seek_door(standing: Standing, *, near_end: bool, call_has_dj: bool) -> Door:
    """Avançar ou voltar na música: quem pediu a música atual move sempre, no modo restrito também. Perto do fim é pular: os outros
    votam para pular; longe dele vale a regra de DJ."""
    if real_dj(standing) or standing.requester:
        return Door.DIRECT
    if near_end:
        return Door.VOTE
    return Door.DIRECT if control_power(standing, call_has_dj=call_has_dj).allowed else Door.FORBID
