"""O estado do player depois de uma ação, para o resultado dela. O player escolhe a próxima música numa tarefa própria, que ainda corre
quando a ação responde: até ela terminar, a música de antes nunca sai como se fosse a seguinte."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from empiremuse.player.service import Ctx


def loading_task(player: Any) -> Any:
    """A tarefa que escolhe e carrega a próxima música, ou que espera um nó para isso, se uma ainda corre."""
    tasks = (getattr(player, name, None) for name in ("track_load_task", "_new_node_task"))
    return next((task for task in tasks if task is not None and not task.done()), None)


def state_after(ctx: Ctx) -> dict[str, Any]:
    """O estado do player para o resultado: a música e a fila de agora ou, enquanto a próxima carrega, só ``pending``. A tarefa que já
    corria antes da ação não conta se há música: ela só termina de desenhar a atual."""
    player = ctx.player
    if player.is_closing:
        return {"track_id": None, "queue_version": None, "pending": False}
    task = loading_task(player)
    if task is not None and (task is not ctx.loading or player.current is None):
        return {"track_id": None, "queue_version": None, "pending": True}
    return {
        "track_id": getattr(player.current, "unique_id", None),
        "queue_version": player.queue.version,
        "pending": False,
    }
