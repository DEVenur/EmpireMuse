"""As músicas achadas pela busca e por link, guardadas no servidor: a tela recebe só um ``ref`` opaco e o devolve para pedir a música.

O ``ref`` é sorteado e vive na gaveta de quem buscou: o de outra pessoa é igual a um que não existe. Só na memória, por ``REF_TTL_S``:
o vencido sai dela no prazo, também se ninguém guardar mais nada.
As músicas tiradas de uma playlist ficam numa gaveta à parte, com os mesmos tetos, e ``take`` nunca a lê: o ``ref`` do desfazer só guarda.
O link delas veio do banco e só vai para a fila por ``play``, que o confere no DNS.
As listas de descobrir ficam numa gaveta à parte, com os mesmos tetos: abrir uma lista nunca tira o que a pessoa buscou.
"""

from __future__ import annotations

import copy
import secrets
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from typing import Any, NamedTuple, Optional

from empiremuse.player.queue_rules import LOOPED
from empiremuse.rules.user_playlists import Item
from empiremuse.utils.music.models.tracks import PartialPlaylist

REF_TTL_S = 15 * 60
REFS_PER_USER = 300
REFS_TOTAL = 20_000
SWEEP_LEAST_S = 1.0  # entre duas limpezas

Later = Callable[[float, Callable[[], None]], Any]  # chama a função daqui a tantos segundos


class _Kept(NamedTuple):
    until: float
    track: Any


def requested(track: Any, user_id: int) -> Any:
    """Uma cópia da música para a fila, pedida por ``user_id``: cada pedido é uma música própria, como no ``/play`` repetido."""
    mine = copy.copy(track)
    mine.info = copy.deepcopy(track.info)
    mine.info.setdefault("extra", {}).update(requester=user_id, track_loops=0, autoplay=False)
    mine.info["extra"].pop(LOOPED, None)  # um pedido novo conta no teto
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


_Drawer = OrderedDict[int, OrderedDict[str, _Kept]]


class RefStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic, later: Optional[Later] = None) -> None:
        """``later``: sem ele o vencido só sai da memória quando alguém guarda outro ``ref``."""
        self._clock, self._later = clock, later
        self._waiting = False  # a próxima limpeza já está marcada
        self._users: _Drawer = OrderedDict()  # da busca e dos links; quem guardou há mais tempo primeiro
        self._undo: _Drawer = OrderedDict()  # do que saiu de uma playlist: a ficha guardada (``Item``), não a faixa
        self._lists: _Drawer = OrderedDict()  # das listas de descobrir
        self._drawers = (self._users, self._undo, self._lists)

    def keep(self, user_id: int, tracks: Iterable[Any]) -> list[str]:
        """Um ``ref`` por música. Acima do teto da pessoa saem os mais antigos dela; acima do total, os de quem buscou há mais tempo."""
        return self._keep(self._users, user_id, tracks)

    def keep_undo(self, user_id: int, items: Iterable[Item]) -> list[str]:
        """O mesmo para o que saiu de uma playlist."""
        return self._keep(self._undo, user_id, items)

    def keep_list(self, user_id: int, tracks: Iterable[Any]) -> list[str]:
        """O mesmo para as músicas de uma lista de descobrir."""
        return self._keep(self._lists, user_id, tracks)

    def _keep(self, drawer: _Drawer, user_id: int, tracks: Iterable[Any]) -> list[str]:
        now = self._clock()
        self._sweep(now)
        mine = drawer.setdefault(user_id, OrderedDict())
        drawer.move_to_end(user_id)
        refs = []
        for track in _light(tracks):
            ref = secrets.token_urlsafe(16)
            mine[ref] = _Kept(now + REF_TTL_S, track)
            refs.append(ref)
        while len(mine) > REFS_PER_USER:
            mine.popitem(last=False)
        while sum(map(len, drawer.values())) > REFS_TOTAL and len(drawer) > 1:
            drawer.popitem(last=False)
        self._plan_sweep(now)
        return refs

    def get(self, user_id: int, ref: str) -> Optional[Any]:
        return self._get(self._users, user_id, ref) or self._get(self._lists, user_id, ref)

    def undo(self, user_id: int, ref: str) -> Optional[Item]:
        """A ficha do que saiu de uma playlist, para guardar de novo."""
        return self._get(self._undo, user_id, ref)

    def _get(self, drawer: _Drawer, user_id: int, ref: str) -> Optional[Any]:
        kept = drawer.get(user_id, {}).get(ref)
        return kept.track if kept is not None and kept.until > self._clock() else None

    def take(self, user_id: int, refs: Sequence[str]) -> Optional[list[Any]]:
        """As músicas destes ``refs``, prontas para a fila; ``None`` se um deles não vale mais ou não é da pessoa."""
        tracks = [self.get(user_id, ref) for ref in refs]
        return None if any(track is None for track in tracks) else [requested(track, user_id) for track in tracks]

    def forget_user(self, user_id: int) -> None:
        for drawer in self._drawers:
            drawer.pop(user_id, None)

    def forget_lists(self, user_id: int) -> None:
        self._lists.pop(user_id, None)

    def forget_all(self) -> None:
        for drawer in self._drawers:
            drawer.clear()

    def _plan_sweep(self, now: float) -> None:
        """Marca uma limpeza para quando o ``ref`` mais antigo vence."""
        if self._later is None or self._waiting:
            return
        kept = (mine for drawer in self._drawers for mine in drawer.values() if mine)
        first = min((next(iter(mine.values())).until for mine in kept), default=None)
        if first is not None:
            self._waiting = True
            self._later(max(first - now, SWEEP_LEAST_S), self._sweep_on_time)

    def _sweep_on_time(self) -> None:
        self._waiting = False
        now = self._clock()
        self._sweep(now)
        self._plan_sweep(now)

    def _sweep(self, now: float) -> None:
        for drawer in self._drawers:
            for user_id, mine in list(drawer.items()):
                while mine and next(iter(mine.values())).until <= now:
                    mine.popitem(last=False)
                if not mine:
                    del drawer[user_id]
