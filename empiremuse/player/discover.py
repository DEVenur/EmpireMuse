"""As listas de descobrir (contrato do player, I8): as mais tocadas no bot, a parada do Deezer e "para você", do Last.fm da pessoa.

Cada linha leva um ``ref`` de quem pediu, como a da busca: serve para a capa, para tocar e para guardar. O número de vezes nunca sai. "Para
você" lê só o vínculo que a pessoa já fez e fica só na memória, por ``YOURS_FOR_S``; o relógio, o apagamento de dados e o desvínculo o tiram
daqui. O log leva só o tipo da falha: a do Last.fm traz o nome da conta no endereço.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from itertools import chain, zip_longest
from typing import Any, NamedTuple, Optional
from urllib.parse import urlsplit

from empiremuse.player.refs import RefStore
from empiremuse.player.results import Refused
from empiremuse.player.saved import track_of
from empiremuse.player.snapshot import found_item, plain, safe_link
from empiremuse.rules.erasure import GLOBAL_DB
from empiremuse.rules.node_links import DEEZER
from empiremuse.rules.user_playlists import Item
from empiremuse.utils.db import DBModel
from empiremuse.utils.music.models import PartialTrack
from empiremuse.utils.track_counts import CountsUnavailable, TrackCounts

logger = logging.getLogger(__name__)

LAST_FM = "last.fm"
LAST_FM_HOSTS = frozenset({"last.fm", "www.last.fm"})
CHART_MAX = 50
CHART_FOR_S = 6 * 3600.0
YOURS_FOR_S = 3600.0
YOURS_USERS = 1000
RETRY_AFTER_S = 60.0  # depois de uma falha o site só é chamado de novo passado isto
SITE_TIMEOUT_S = 10.0
KNOWN, SEEDS, YOURS_MAX = 50, 5, 20
DURATION_MAX_S = 24 * 3600
LAST_FM_AT_ONCE = 5

UnsafeLinks = Callable[[int, Iterable[str]], Awaitable[frozenset[str] | Refused]]
Rows = list[dict[str, Any]]


class DiscoverUnavailable(Exception):
    """O banco ou o site de fora falhou e não há lista guardada."""


class _Yours(NamedTuple):
    account: str
    until: float
    songs: Optional[tuple[Item, ...]]  # ``None``: a última consulta falhou
    timer: asyncio.TimerHandle  # tira daqui quando ``until`` chega


def _duration_ms(seconds: object) -> int:
    """0 é desconhecida: também a que não é um número ou passa de ``DURATION_MAX_S``."""
    try:
        length = float(str(seconds))
    except ValueError:
        return 0
    return int(length * 1000) if 0 <= length <= DURATION_MAX_S else 0


def chart_songs(data: Any) -> tuple[Item, ...]:
    """As faixas da resposta do Deezer, na ordem dele; a que veio sem a forma esperada sai."""
    songs = []
    for entry in data["data"][:CHART_MAX]:
        try:
            song = Item(
                "",
                DEEZER,
                plain(entry["title"]),
                plain(entry["artist"]["name"]),
                _duration_ms(entry["duration"]),
                entry["link"],
                entry["album"].get("cover_big"),
            )
        except KeyError, TypeError, AttributeError:
            continue
        if song.title and track_of(song, 0) is not None:
            songs.append(song)
    return tuple(songs)


def _named(entry: Any) -> Optional[tuple[str, str]]:
    """O título e o artista de uma faixa do Last.fm."""
    try:
        title, artist = plain(entry["name"]), plain(entry["artist"]["name"])
    except KeyError, TypeError:
        return None
    return (title, artist) if title and artist else None


def last_fm_link(url: object) -> Optional[str]:
    """O link se ele é o de uma música do Last.fm: ele aparece com esse nome para a call inteira."""
    if (link := safe_link(url)) is None:
        return None
    parts = urlsplit(link)
    return link if parts.hostname in LAST_FM_HOSTS and parts.path.startswith("/music/") else None


def _same(names: tuple[str, str]) -> tuple[str, str]:
    return names[0].casefold(), names[1].casefold()


def mixed(known: Sequence[Any], similar: Iterable[Sequence[Any]]) -> tuple[Item, ...]:
    """As parecidas de cada música, uma de cada por vez, sem as que a pessoa já ouve e sem repetir."""
    seen = {_same(names) for names in map(_named, known) if names is not None}
    songs: list[Item] = []
    for entry in chain.from_iterable(zip_longest(*similar)):
        names = _named(entry)
        link = last_fm_link(entry.get("url")) if names is not None else None
        if names is None or link is None or _same(names) in seen:
            continue
        seen.add(_same(names))
        songs.append(Item("", LAST_FM, *names, _duration_ms(entry.get("duration")), link))
    return tuple(songs[:YOURS_MAX])


def _last_fm_track(song: Item, user_id: int) -> PartialTrack:
    """Só o nome da música e o do artista: o player a procura quando a vez dela chega, como no link do Last.fm pedido ao ``/play``."""
    return PartialTrack(
        uri=song.url,
        title=song.title,
        author=song.author,
        duration=song.duration_ms or 0,
        requester=user_id,
        source_name=LAST_FM,
    )


class Discover:
    def __init__(
        self,
        pool: Any,
        counts: TrackCounts,
        refs: RefStore,
        unsafe_links: UnsafeLinks,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._pool, self._counts, self._refs = pool, counts, refs
        self._unsafe_links, self._clock = unsafe_links, clock
        self._charting = asyncio.Lock()
        self._chart: Optional[tuple[Item, ...]] = None
        self._chart_until = float("-inf")
        self._yours: OrderedDict[int, _Yours] = OrderedDict()  # a lida há mais tempo primeiro
        self._jobs: dict[tuple[int, str], asyncio.Task[Optional[tuple[Item, ...]]]] = {}  # (pessoa, conta)
        self._forgets = 0  # quantas vezes alguém foi esquecido: o que começou a ser lido antes não fica guardado
        self._last_fm_seats = asyncio.Semaphore(LAST_FM_AT_ONCE)

    @property
    def has_last_fm(self) -> bool:
        return self._pool.last_fm is not None

    # ------------------------------------------------------------------ as três listas, sem os ``refs``

    async def top(self, user_id: int) -> list[Any]:
        """As mais tocadas no bot; vazia enquanto não há músicas suficientes."""
        try:
            songs = await self._counts.top()
        except CountsUnavailable:
            raise DiscoverUnavailable from None
        tracks = [track for song in songs if (track := track_of(song, user_id)) is not None]
        unsafe = await self._unsafe_links(user_id, (track.uri for track in tracks))  # o link veio do banco
        if isinstance(unsafe, Refused):  # a vez da pessoa não chegou: nenhum link foi conferido
            raise DiscoverUnavailable
        return [track for track in tracks if track.uri not in unsafe]

    async def chart(self, user_id: int) -> list[Any]:
        """A parada do Deezer. Se ele falha, a última que ele deu continua valendo."""
        async with self._charting:
            if self._clock() >= self._chart_until:
                await self._read_chart()
        if self._chart is None:
            raise DiscoverUnavailable
        return [track for song in self._chart if (track := track_of(song, user_id)) is not None]

    async def _read_chart(self) -> None:
        try:
            async with asyncio.timeout(SITE_TIMEOUT_S):
                songs = chart_songs(await self._pool.deezer.request("chart/0/tracks", {"limit": CHART_MAX}))
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Descobrir: a parada do Deezer não foi lida (%s)", type(error).__name__)
            songs = ()
        if songs:
            self._chart = songs
        self._chart_until = self._clock() + (CHART_FOR_S if songs else RETRY_AFTER_S)

    async def for_you(self, user_id: int, alive: Callable[[], bool]) -> Optional[list[Any]]:
        """As parecidas com as que a pessoa mais ouve no Last.fm; ``None`` se ela não tem o vínculo. ``alive``: a sessão ainda vale?"""
        read_at, forgets = self._pool.erasure_tombstones.now(), self._forgets
        account = await self._account(user_id)
        if account is None:
            self._drop(user_id)
            return None
        kept = self._yours.get(user_id)
        if kept is not None and kept.account == account and self._clock() < kept.until:
            songs = kept.songs
        else:
            songs = await self._ask_for(user_id, account, lambda: alive() and self._may_keep(user_id, read_at, forgets))
        if songs is None:
            raise DiscoverUnavailable
        return [_last_fm_track(song, user_id) for song in songs]

    async def _account(self, user_id: int) -> Optional[str]:
        """A conta do Last.fm que a pessoa vinculou. A chave da sessão dela não é usada: o que se lê é público no perfil."""
        if not self.has_last_fm:
            return None
        try:
            docs = await self._pool.database.query_data(  # ``get_data`` criaria o documento de quem não tem
                db_name=DBModel.users, collection=GLOBAL_DB, filter={"_id": str(user_id)}, projection={"lastfm": 1}
            )
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Descobrir: o vínculo com o Last.fm não foi lido (%s)", type(error).__name__)
            raise DiscoverUnavailable from None
        link = next((doc.get("lastfm") for doc in docs), None) or {}
        return str(link["username"]) if link.get("sessionkey") and link.get("username") else None

    def _may_keep(self, user_id: int, read_at: float, forgets: int) -> bool:
        return forgets == self._forgets and not self._pool.erasure_tombstones.stale(user_id, read_at)

    async def _ask_for(self, user_id: int, account: str, may_keep: Callable[[], bool]) -> Optional[tuple[Item, ...]]:
        """Um pedido por pessoa e conta ao mesmo tempo: quem chega depois espera o mesmo."""
        key = (user_id, account)
        job = self._jobs.get(key)
        if job is None:
            job = asyncio.create_task(self._similar_to(account))
            self._jobs[key] = job
            job.add_done_callback(lambda done: self._job_done(key, done))
        await asyncio.wait({job})
        if job.cancelled():  # o apagamento de dados ou o desvínculo parou o pedido
            return None
        songs = job.result()
        # daqui até guardar não há ``await``: o apagamento já feito é visto, e o que vier depois limpa
        if may_keep():
            self._drop(user_id)
            wait = RETRY_AFTER_S if songs is None else YOURS_FOR_S
            timer = asyncio.get_running_loop().call_later(wait, self._drop, user_id)
            self._yours[user_id] = _Yours(account, self._clock() + wait, songs, timer)
            while len(self._yours) > YOURS_USERS:
                self._drop(next(iter(self._yours)))
        return songs

    def _drop(self, user_id: int) -> None:
        if (kept := self._yours.pop(user_id, None)) is not None:
            kept.timer.cancel()

    def _job_done(self, key: tuple[int, str], job: asyncio.Task[Optional[tuple[Item, ...]]]) -> None:
        if self._jobs.get(key) is job:
            del self._jobs[key]

    async def _similar_to(self, account: str) -> Optional[tuple[Item, ...]]:
        try:
            async with asyncio.timeout(SITE_TIMEOUT_S):
                known = await self._last_fm("user_top_tracks", account, limit=KNOWN)
                seeds = [names for names in map(_named, known) if names is not None][:SEEDS]
                found = await asyncio.gather(
                    *(self._last_fm("get_similar_tracks", *names) for names in seeds), return_exceptions=True
                )
                similar = [each for each in found if not isinstance(each, BaseException)]
                if seeds and not similar:
                    raise DiscoverUnavailable
                return mixed(known, similar)
        except Exception as error:  # noqa: BLE001 - só o tipo: o texto traz a conta da pessoa
            logger.warning("Descobrir: o Last.fm não respondeu (%s)", type(error).__name__)
            return None

    async def _last_fm(self, method: str, *args: Any, **kwargs: Any) -> list[Any]:
        async with self._last_fm_seats:
            found = await getattr(self._pool.last_fm, method)(*args, **kwargs)
        return found if isinstance(found, list) else [found]  # com uma só música ele manda a música, não a lista

    # ------------------------------------------------------------------ o que sai, e o que se esquece

    def rows(self, user_id: int, tracks: Sequence[Any]) -> Rows:
        refs = self._refs.keep_list(user_id, tracks)
        return [
            {**found_item(track, ref), "duration_ms": track.duration or None}  # o Last.fm nem sempre diz a duração
            for track, ref in zip(tracks, refs, strict=True)
        ]

    def forget_user(self, user_id: int) -> None:
        """O apagamento de dados e a troca ou o fim do vínculo com o Last.fm. As músicas das listas já mostradas a ela também
        deixam de valer; as da busca só saem no apagamento."""
        self._forgets += 1
        self._refs.forget_lists(user_id)
        self._drop(user_id)
        for key in [key for key in self._jobs if key[0] == user_id]:
            self._jobs.pop(key).cancel()

    def forget_all(self) -> None:
        self._forgets += 1
        for user_id in {*self._yours, *(key[0] for key in self._jobs)}:
            self.forget_user(user_id)
