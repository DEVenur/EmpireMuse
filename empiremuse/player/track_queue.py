"""A fila do player com versão: toda mudança soma 1, e ``version`` (``<época>.<contador>``) diz a quem espera uma fila se ela mudou.

Nada é calculado sobre os itens: os lugares que mexem na fila continuam iguais. A fila é criada uma vez por player e nunca trocada.
"""

from __future__ import annotations

import secrets
from collections import deque
from collections.abc import Iterable
from typing import Any


class TrackQueue(deque):
    def __init__(self, items: Iterable[Any] = (), *, epoch: int | None = None) -> None:
        super().__init__(items)
        self.epoch = secrets.randbelow(2**31) if epoch is None else epoch
        self.counter = 0

    @property
    def version(self) -> str:
        return f"{self.epoch}.{self.counter}"

    def copy(self) -> TrackQueue:
        return TrackQueue(self, epoch=self.epoch)

    def __copy__(self) -> TrackQueue:
        return self.copy()

    def __reduce__(self):  # cópia profunda e pickle levam só os itens, numa fila nova
        return (TrackQueue, (list(self),))


def _counted(name: str):
    method = getattr(deque, name)

    def mutate(self: TrackQueue, *args: Any) -> Any:
        result = method(self, *args)
        self.counter += 1
        return self if name in ("__iadd__", "__imul__") else result

    mutate.__name__ = name
    return mutate


for _name in (
    "append",
    "appendleft",
    "extend",
    "extendleft",
    "insert",
    "pop",
    "popleft",
    "remove",
    "clear",
    "rotate",
    "reverse",
    "__setitem__",
    "__delitem__",
    "__iadd__",
    "__imul__",
):
    setattr(TrackQueue, _name, _counted(_name))
