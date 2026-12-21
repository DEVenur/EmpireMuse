"""As músicas achadas pela busca e por link, guardadas no servidor: a tela recebe só um ``ref`` opaco e o devolve para pedir a música.

O ``ref`` é sorteado e vive na gaveta de quem buscou: o de outra pessoa é igual a um que não existe. Só na memória, por ``REF_TTL_S``.
"""

from __future__ import annotations

import copy
import secrets
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from typing import Any, NamedTuple, Optional

from empiremuse.utils.music.models.tracks import PartialPlaylist

REF_TTL_S = 15 * 60
REFS_PER_USER = 300
REFS_TOTAL = 20_000


class _Kept(NamedTuple):
    until: float
    track: Any


def requested(track: Any, user_id: int) -> Any:
    """Uma cópia da música para a fila, pedida por ``user_id``: cada pedido é uma música própria, como no ``/play`` repetido."""
    mine = copy.copy(track)
    mine.info = copy.deepcopy(track.info)
    mine.info.setdefault("extra", {}).update(requester=user_id, track_loops=0, autoplay=False)
    mine.unique_id = uuid.uuid4().hex[:10]
    return mine


def asked_again(track: Any, user_id: int) -> Any:
    """A mesma música do histórico, com o mesmo id, agora de ``user_id``."""
    mine = requested(track, user_id)
    mine.unique_id = track.unique_id
    return mine


def _light(tracks: Iterable[Any]) -> list[Any]:
    """Cópias em que a playlist é só o nome e o link: a do nó traz todas as músicas dela, muito mais que as guardadas."""
    shells: dict[int, PartialPlaylist] = {}
    copies = []
    for track in tracks:
        kept = copy.copy(track)
        if (whole := getattr(track, "playlist", None)) is not None:
            if id(whole) not in shells:
                shells[id(whole)] = PartialPlaylist({"playlistInfo": dict(whole.data["playlistInfo"])}, whole.url)
            kept.playlist = shells[id(whole)]
        copies.append(kept)
    return copies


class RefStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._users: OrderedDict[int, OrderedDict[str, _Kept]] = OrderedDict()  # quem guardou há mais tempo primeiro

    def keep(self, user_id: int, tracks: Iterable[Any]) -> list[str]:
        """Um ``ref`` por música. Acima do teto da pessoa saem os mais antigos dela; acima do total, os de quem buscou há mais tempo."""
        now = self._clock()
        self._sweep(now)
        mine = self._users.setdefault(user_id, OrderedDict())
        self._users.move_to_end(user_id)
        refs = []
        for track in _light(tracks):
            ref = secrets.token_urlsafe(16)
            mine[ref] = _Kept(now + REF_TTL_S, track)
            refs.append(ref)
        while len(mine) > REFS_PER_USER:
            mine.popitem(last=False)
        while sum(map(len, self._users.values())) > REFS_TOTAL and len(self._users) > 1:
            self._users.popitem(last=False)
        return refs

    def get(self, user_id: int, ref: str) -> Optional[Any]:
        kept = self._users.get(user_id, {}).get(ref)
        return kept.track if kept is not None and kept.until > self._clock() else None

    def take(self, user_id: int, refs: Sequence[str]) -> Optional[list[Any]]:
        """As músicas destes ``refs``, prontas para a fila; ``None`` se um deles não vale mais ou não é da pessoa."""
        tracks = [self.get(user_id, ref) for ref in refs]
        return None if any(track is None for track in tracks) else [requested(track, user_id) for track in tracks]

    def forget_user(self, user_id: int) -> None:
        self._users.pop(user_id, None)

    def forget_all(self) -> None:
        self._users.clear()

    def _sweep(self, now: float) -> None:
        for user_id, mine in list(self._users.items()):
            while mine and next(iter(mine.values())).until <= now:
                mine.popitem(last=False)
            if not mine:
                del self._users[user_id]
