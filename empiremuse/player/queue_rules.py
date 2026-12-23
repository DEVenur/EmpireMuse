"""Regras puras da fila: o teto de músicas (PT-21), de quem é uma música e a conta do desfazer.

``MAX_QUEUE_TECHNICAL`` vale sempre, também com ``QUEUE_MAX_ENTRIES`` em 0 e para o dono do bot, que só não tem a opção.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any, Optional

MAX_QUEUE_TECHNICAL = 2000
UNDO_WINDOW_S = 30
QUEUE_CAP_PER_PERSON = 5  # músicas de uma pessoa esperando a vez; o DJ de verdade não tem teto
LOOPED = "looped"  # em ``info["extra"]``: a música já tocou e voltou pela repetição da fila


def queue_limit(option: int, *, owner: bool = False) -> int:
    """Quantas músicas a fila aceita. ``option``: ``QUEUE_MAX_ENTRIES`` (0 = sem opção)."""
    return MAX_QUEUE_TECHNICAL if owner or option <= 0 else min(option, MAX_QUEUE_TECHNICAL)


def queue_room(length: int, option: int, *, owner: bool = False) -> int:
    """Quantas músicas ainda entram numa fila de ``length``."""
    return max(0, queue_limit(option, owner=owner) - length)


def arrange(
    queue: Sequence[Any], tracks: Sequence[Any], index: Optional[int], limit: int, *, may_move: bool
) -> tuple[list[Any], list[Any]]:
    """A fila com ``tracks`` a partir de ``index`` (``None``: o fim), até ``limit``, e as que entraram. Uma música que já está na fila só
    muda de lugar com ``may_move`` e não ocupa outra vaga; sem isso ela fica onde está e não conta."""
    waiting = {track.unique_id for track in queue}
    chosen: list[Any] = []
    room = limit - len(queue)
    for track in tracks:
        if track.unique_id in waiting:
            if may_move:
                chosen.append(track)
        elif room > 0:
            chosen.append(track)
            room -= 1
    ids = {track.unique_id for track in chosen}
    rest = [track for track in queue if track.unique_id not in ids]
    at = len(rest) if index is None else min(index, len(rest))
    return rest[:at] + chosen + rest[at:], chosen


def owns(track: Any, user_id: int) -> bool:
    """A música é da pessoa que a pediu; as sugestões do autoplay e da estação não são de ninguém."""
    return not track.autoplay and track.requester == user_id


def free_slots(queue: Sequence[Any], requests: Sequence[Any], user_id: int, *, looping: bool) -> int:
    """Quantas músicas a pessoa ainda pode pôr: o teto menos as dela na fila (a que toca não está nela) e nos pedidos que esperam o DJ.
    ``looping``: a fila está em repetição; só então as que ela trouxe de volta, que já tiveram a vez, não contam."""
    waiting = sum(owns(track, user_id) and not (looping and _looped(track)) for track in queue)
    asked = sum(len(request.tracks) for request in requests if request.user_id == user_id)
    return max(0, QUEUE_CAP_PER_PERSON - waiting - asked)


def _looped(track: Any) -> bool:
    return bool(getattr(track, "info", {}).get("extra", {}).get(LOOPED))


def forget_loops(tracks: Sequence[Any]) -> None:
    """A repetição da fila foi desligada: as que voltaram por ela passam a contar, também se ela for ligada de novo."""
    for track in tracks:
        if _looped(track):
            del track.info["extra"][LOOPED]


@dataclass(frozen=True)
class Undo:
    """O que a última ação que tem volta tirou da fila (``taken``: posição e música, em ordem) e, no ``replace``, os ids que ela pôs
    (``added``). ``until``: relógio do serviço. ``radio_epoch``: uma rádio ou estação que começou depois descartou a fila de antes.
    ``autoplay``: as músicas são das sugestões, não da fila."""

    id: str
    user_id: int
    until: float
    radio_epoch: int
    taken: tuple[tuple[int, Any], ...]
    added: frozenset[str] = frozenset()
    autoplay: bool = False


def restore(items: Sequence[Any], undo: Undo, room: int) -> tuple[list[Any], int, int]:
    """A fila depois do desfazer, quantas músicas voltaram e quantas não couberam. ``room``: o que cabe além de ``items``."""
    kept = [track for track in items if track.unique_id not in undo.added]
    present = {track.unique_id for track in kept}
    missing = [(position, track) for position, track in undo.taken if track.unique_id not in present]
    back = missing[: max(0, room + len(items) - len(kept))]
    for position, track in back:
        kept.insert(position, track)
    return kept, len(back), len(missing) - len(back)


def placed(items: Sequence[Any], chosen: Collection[str], index: int) -> list[Any]:
    """As músicas ``chosen``, juntas e na ordem da fila, no lugar ``index`` contado sem elas."""
    moving = [track for track in items if track.unique_id in chosen]
    rest = [track for track in items if track.unique_id not in chosen]
    return [*rest[:index], *moving, *rest[index:]]
