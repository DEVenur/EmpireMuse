"""As operações da fila do ``PlayerControlService``: tirar, mover, embaralhar, inverter, girar, limpar e desfazer.

Quem muda a fila dos outros é só o DJ de verdade (núcleo 4b), sem voto; cada um tira as próprias músicas, também no modo restrito.
Nenhuma promove a DJ. O desfazer (``Done.fields["undo"]``) existe só depois de tirar, limpar ou trocar a fila, por ``UNDO_WINDOW_S``.
"""

from __future__ import annotations

import asyncio
import random
import secrets
from collections.abc import Collection, Iterable, Sequence
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from empiremuse.player.authority import real_dj
from empiremuse.player.results import Refused, Result
from empiremuse.player.queue_rules import (
    free_slots,
    MAX_QUEUE_TECHNICAL,
    UNDO_WINDOW_S,
    Undo,
    owns,
    placed,
    queue_limit,
    queue_room,
    restore,
)

if TYPE_CHECKING:
    from empiremuse.player.control_lock import OnWait
    from empiremuse.player.results import Actor
    from empiremuse.player.service import Ctx

SHUFFLE_MIN = 3
REVERSE_MIN = 2
NOT_DJ = Refused("forbidden", {"reason": "not_dj"})


def queue_changed(player: Any) -> Refused:
    return Refused("queue_changed", {"queue_version": player.queue.version})


async def songs_limit(ctx: Ctx) -> int:
    """Quantas músicas a fila aceita neste pedido."""
    option = ctx.call.bot.config["QUEUE_MAX_ENTRIES"]
    return queue_limit(option, owner=option > 0 and await ctx.call.bot.is_owner(ctx.place.member))


def confirm_leaving(player: Any) -> Refused:
    """A rádio só para com a confirmação da pessoa. A versão da fila diz de que player é a pergunta: devolvida em ``expected_queue``, a
    confirmação não vale para o de outra call."""
    return Refused("radio_confirm_required", {"queue_version": player.queue.version})


def refill(items: Any, tracks: Iterable[Any]) -> None:
    """Troca o conteúdo da fila sem trocar a fila (quem espera uma versão dela vê que mudou)."""
    tracks = list(tracks)
    items.clear()
    items.extend(tracks)


Gone = list[tuple[Any, int, Any]]  # o que saiu do histórico: a lista, o lugar e a música


def forget_history(player: Any, ids: set[str]) -> Gone:
    """A música pedida de novo sai do histórico e das que falharam: ela está em um lugar só. Devolve o que saiu, para o
    ``back_to_history``."""
    gone: Gone = []
    for items in (player.played, player.failed_tracks):
        found = [(items, position, track) for position, track in enumerate(items) if track.unique_id in ids]
        if found:
            refill(items, [track for track in items if track.unique_id not in ids])
            gone += found
    return gone


def back_to_history(gone: Gone, ids: set[str]) -> None:
    """As músicas ``ids`` voltam ao lugar em que estavam, contado sem as que não voltam."""
    for items, position, track in gone:
        if track.unique_id in ids:
            lost = sum(old is items and at < position and other.unique_id not in ids for old, at, other in gone)
            tracks = list(items)
            tracks.insert(position - lost, track)
            refill(items, tracks)


def list_with(player: Any, track_ids: Collection[str]) -> tuple[Any, bool]:
    """A lista onde estas músicas estão, a fila ou as sugestões do autoplay, e se ela é a das sugestões."""
    if any(track.unique_id in track_ids for track in player.queue):
        return player.queue, False
    return player.queue_autoplay, True


def remember_undo(
    player: Any,
    user_id: int,
    now: float,
    taken: Sequence[tuple[int, Any]],
    *,
    added: Iterable[str] = (),
    autoplay=False,
) -> dict[str, Any]:
    """Guarda a volta desta ação no lugar da anterior e devolve o que a resposta leva (``expires_ms``: quanto tempo ela vale)."""
    undo_id, until = secrets.token_urlsafe(12), now + UNDO_WINDOW_S
    player.queue_undo = Undo(undo_id, user_id, until, player.radio_epoch, tuple(taken), frozenset(added), autoplay)
    return {"id": undo_id, "expires_ms": UNDO_WINDOW_S * 1000}


def suggestions_room(suggestions: Any) -> int:
    """Quantas sugestões do autoplay ainda cabem: a lista tem o próprio teto, e a fila cheia não conta."""
    limit = MAX_QUEUE_TECHNICAL if suggestions.maxlen is None else suggestions.maxlen
    return limit - len(suggestions)


_saves: set[asyncio.Task[Any]] = set()


def _save_now(bot: Any, player: Any) -> None:
    """Grava a sessão deste player agora, sem esperar o salvamento periódico (o próprio ``save_info`` pula a rádio)."""
    if (cog := bot.get_cog("PlayerSession")) is None:
        return
    task = asyncio.get_running_loop().create_task(cog.save_info(player))
    _saves.add(task)
    task.add_done_callback(_saves.discard)


class QueueOps:
    """A parte da fila do serviço (``PlayerControlService``)."""

    pool: Any
    now: Callable[[], float]
    _guarded: Callable[..., Awaitable[Result]]
    _commit: Callable[..., Awaitable[Result]]
    forget_requests: Callable[[int], None]

    async def queue_remove(self, actor: Actor, track_ids: Collection[str], *, on_wait: OnWait = None) -> Result:
        """Tira estas músicas; se uma delas não é de quem pede e ele não é DJ de verdade, nenhuma sai."""

        async def body(ctx: Ctx) -> Result:
            return await self._take_out(ctx, set(track_ids))

        return await self._guarded(actor, "queue_remove", body, on_wait=on_wait)

    async def queue_clear(
        self,
        actor: Actor,
        *,
        track_ids: Optional[Collection[str]] = None,
        expected_queue: Optional[str] = None,
        on_wait: OnWait = None,
    ) -> Result:
        """Limpa a fila. Com ``track_ids`` (os filtros do comando) só estas saem, pela regra do ``queue_remove``."""

        async def body(ctx: Ctx) -> Result:
            if track_ids is not None:
                return await self._take_out(ctx, set(track_ids))
            if not real_dj(ctx.standing):
                return NOT_DJ
            if not ctx.player.queue:
                return Refused("unchanged", {"reason": "queue_empty"})
            return await self._take_out(ctx, {track.unique_id for track in ctx.player.queue})

        return await self._guarded(actor, "queue_clear", body, expected_queue=expected_queue, on_wait=on_wait)

    async def _take_out(self, ctx: Ctx, track_ids: Collection[str]) -> Result:
        player = ctx.player
        source, autoplay = list_with(player, track_ids)
        chosen = [track for track in source if track.unique_id in track_ids]
        if not chosen:
            return queue_changed(player)
        if not real_dj(ctx.standing) and not all(owns(track, ctx.actor.user_id) for track in chosen):
            return NOT_DJ

        async def effect() -> None:
            taken = [(index, track) for index, track in enumerate(source) if track.unique_id in track_ids]
            refill(source, [track for track in source if track.unique_id not in track_ids])
            ctx.fields["tracks"] = [track for _, track in taken]
            ctx.fields["undo"] = remember_undo(player, ctx.actor.user_id, self.now(), taken, autoplay=autoplay)
            if autoplay:
                player.refuse_suggestions(ctx.fields["tracks"])
            else:
                player.prepare_suggestion()  # a fila pode ter ficado vazia

        return await self._commit(ctx, None, effect)

    async def queue_move(
        self,
        actor: Actor,
        track_ids: Collection[str],
        *,
        before_id: Optional[str] = None,
        position: Optional[int] = None,
        expected_queue: Optional[str] = None,
        on_wait: OnWait = None,
    ) -> Result:
        """Leva estas músicas, juntas, para antes de ``before_id`` (``None``: o fim) ou para a posição ``position`` (1 = a próxima)."""

        async def body(ctx: Ctx) -> Result:
            player, chosen = ctx.player, set(track_ids)
            if not real_dj(ctx.standing):
                return NOT_DJ
            source, _ = list_with(player, chosen)
            rest = [track.unique_id for track in source if track.unique_id not in chosen]
            if len(rest) == len(source) or (before_id is not None and before_id not in rest):
                return queue_changed(player)
            index = max(0, position - 1) if position is not None else rest.index(before_id) if before_id else len(rest)
            # só as que ainda estão na lista: uma que saiu durante a espera não foi movida
            ctx.fields["tracks"] = [track for track in source if track.unique_id in chosen]
            return await self._reorder(ctx, source, placed(source, chosen, index))

        return await self._guarded(actor, "queue_move", body, expected_queue=expected_queue, on_wait=on_wait)

    async def queue_rotate(self, actor: Actor, track_id: str, *, on_wait: OnWait = None) -> Result:
        """Gira a fila até esta música ser a próxima: as de antes vão para o fim, na mesma ordem."""

        async def body(ctx: Ctx) -> Result:
            if not real_dj(ctx.standing):
                return NOT_DJ
            source, autoplay = list_with(ctx.player, {track_id})
            index = next((n for n, track in enumerate(source) if track.unique_id == track_id), None)
            if index is None:
                return queue_changed(ctx.player)
            if index == 0 and not (autoplay and ctx.player.queue):
                return Refused("unchanged", {"reason": "already_next"})
            tracks = list(source)
            return await self._reorder(ctx, source, tracks[index:] + tracks[:index])

        return await self._guarded(actor, "queue_rotate", body, on_wait=on_wait)

    async def queue_shuffle(
        self, actor: Actor, *, expected_queue: Optional[str] = None, on_wait: OnWait = None
    ) -> Result:
        def order(tracks: list[Any]) -> list[Any]:
            return random.sample(tracks, len(tracks))

        return await self._whole(actor, "queue_shuffle", order, SHUFFLE_MIN, expected_queue, on_wait)

    async def queue_reverse(
        self, actor: Actor, *, expected_queue: Optional[str] = None, on_wait: OnWait = None
    ) -> Result:
        return await self._whole(actor, "queue_reverse", lambda t: t[::-1], REVERSE_MIN, expected_queue, on_wait)

    async def _whole(
        self,
        actor: Actor,
        op: str,
        order: Callable[[list[Any]], list[Any]],
        minimum: int,
        expected_queue: Optional[str],
        on_wait: OnWait,
    ) -> Result:
        async def body(ctx: Ctx) -> Result:
            if not real_dj(ctx.standing):
                return NOT_DJ
            queue = ctx.player.queue
            if len(queue) < minimum:
                return Refused("unchanged", {"reason": f"{op}_min"})
            return await self._reorder(ctx, queue, order(list(queue)))

        return await self._guarded(actor, op, body, expected_queue=expected_queue, on_wait=on_wait)

    async def _reorder(self, ctx: Ctx, source: Any, tracks: list[Any]) -> Result:
        before = list(source)

        async def effect() -> None:
            if tracks != before:
                refill(source, tracks)

        return await self._commit(ctx, None, effect)

    # ------------------------------------------------------------------ desfazer

    async def queue_undo(self, actor: Actor, undo_id: str, *, on_wait: OnWait = None) -> Result:
        """Desfaz a última ação que tem volta: só quem a fez, na call, até ``UNDO_WINDOW_S`` depois."""

        async def body(ctx: Ctx) -> Result:
            player, undo = ctx.player, ctx.player.queue_undo
            if (
                undo is None
                or undo.id != undo_id
                or undo.user_id != ctx.actor.user_id
                or self.now() >= undo.until
                or undo.radio_epoch != player.radio_epoch
            ):
                return Refused("undo_expired")
            source = player.queue_autoplay if undo.autoplay else player.queue
            room = suggestions_room(source) if undo.autoplay else await self.room(ctx)

            async def effect() -> Optional[Refused]:
                if player.queue_undo is not undo or undo.radio_epoch != player.radio_epoch:
                    return Refused("undo_expired")  # apagado, trocado ou de antes de uma rádio, durante a última espera
                most = room
                if not undo.autoplay and not real_dj(ctx.standing):  # o desfazer não passa do teto por pessoa
                    most = min(
                        room,
                        free_slots(
                            player.queue, player.requests.items, ctx.actor.user_id, looping=player.loop == "queue"
                        ),
                    )
                tracks, added, skipped = restore(list(source), undo, most)
                refill(source, tracks)
                player.queue_undo = None
                ctx.fields.update(added=added, skipped=skipped)
                if player.current is None and player.queue:
                    await player.process_next()
                return None

            return await self._commit(ctx, None, effect)

        return await self._guarded(actor, "queue_undo", body, on_wait=on_wait)

    async def room(self, ctx: Ctx) -> int:
        """Quantas músicas ainda cabem na fila deste player para quem age."""
        option = ctx.call.bot.config["QUEUE_MAX_ENTRIES"]
        owner = option > 0 and await ctx.call.bot.is_owner(ctx.place.member)
        return queue_room(len(ctx.player.queue), option, owner=owner)

    def forget_user(self, user_id: int) -> None:
        """O apagamento de dados da pessoa: some a volta que ela tinha, a que guarda músicas pedidas por ela, os pedidos dela que
        esperam o DJ (PT-33) e o gosto dela na memória do player."""
        self.forget_requests(user_id)
        for bot in self.pool.get_all_bots():
            for player in list(bot.music.players.values()):
                undo = getattr(player, "queue_undo", None)
                if undo is not None and (undo.user_id == user_id or any(t.requester == user_id for _, t in undo.taken)):
                    player.queue_undo = None
                if not player.forget_person(user_id):
                    continue
                if getattr(player, "_session_resuming", False):
                    player._erasure_unsaved = True  # gravada quando a retomada acaba (``end_session_resume``)
                else:
                    _save_now(
                        bot, player
                    )  # a marca vai à sessão já: uma queda antes do salvamento periódico não a perde
