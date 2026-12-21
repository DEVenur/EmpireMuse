"""Quem ainda prepara um player parado: um pedido recusado só o desfaz se nenhum outro conta com ele."""

from __future__ import annotations

from collections.abc import Callable, Hashable
from typing import Any
from weakref import WeakKeyDictionary

PREPARING_S = (
    15 * 60
)  # a vida de uma interação: um comando que terminou sem pedir nada (busca vazia, cancelado) deixa de contar


def request_of(inter: Any) -> Hashable:
    """O que identifica o pedido de um comando, do player criado até o ``enqueue`` (o contexto de prefixo só tem a mensagem)."""
    return getattr(inter, "id", None) or getattr(getattr(inter, "message", None), "id", None) or id(inter)


def _idle(player: Any) -> bool:
    """Um player que ninguém ouve nem espera: sem música, fila, rádio ou estação, e que não fica na call à espera de música."""
    return (
        player.current is None
        and not player.queue
        and not (player.is_closing or player.locked or player.keep_connected)
        and player.radio_mode is None
        and player.station is None
        and player.radio_id is None
    )


class Preparing:
    def __init__(self, now: Callable[[], float]) -> None:
        self.now = now
        self._requests: WeakKeyDictionary[Any, dict[Hashable, float]] = WeakKeyDictionary()

    def _others(self, player: Any, request: Hashable) -> dict[Hashable, float]:
        now = self.now()
        marks = self._requests.get(player, {})
        return {who: at for who, at in marks.items() if who != request and now - at < PREPARING_S}

    def mark(self, player: Any, request: Hashable) -> None:
        """``request`` conta com este player. Com uma música tocando não precisa: ele não é desfeito."""
        if player.current is None:
            self._requests[player] = self._others(player, request) | {request: self.now()}

    async def finish(self, request: Hashable, *, refused: bool, joined: Any = None) -> None:
        """O pedido terminou. Recusado: desfaz o player parado em que só ele contava, se está fora da call ou foi ele que o pôs lá
        (``joined``)."""
        for player in [player for player, marks in self._requests.items() if request in marks]:
            if others := self._others(player, request):
                self._requests[player] = others
                continue
            del self._requests[player]
            if refused and (player is joined or not player.is_connected) and _idle(player):
                await player.destroy()
