"""O estado do player depois de uma ação, para o resultado dela. O player escolhe a próxima música numa tarefa própria, que ainda corre
quando a ação responde: até ela terminar, a música de antes nunca sai como se fosse a seguinte."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from empiremuse.player.service import Ctx


def _loading(player: Any) -> bool:
    """A próxima música ainda é escolhida, ou espera um nó? A tarefa que já trocou a música (``started_by``) só termina de desenhá-la."""
    load, node = (getattr(player, name, None) for name in ("track_load_task", "_new_node_task"))
    if node is not None and not node.done():
        return True
    return load is not None and not load.done() and load is not getattr(player, "started_by", None)


def state_after(ctx: Ctx) -> dict[str, Any]:
    """O estado do player para o resultado: a música e a fila de agora ou, enquanto a próxima carrega, só ``pending``."""
    player = ctx.player
    if player.is_closing or getattr(player, "closing", None) is not None:  # o ``destroy`` só agenda o fechamento
        return {"track_id": None, "queue_version": None, "pending": False}
    if _loading(player):
        return {"track_id": None, "queue_version": None, "pending": True}
    return {
        "track_id": getattr(player.current, "unique_id", None),
        "queue_version": player.queue.version,
        "pending": False,
    }
