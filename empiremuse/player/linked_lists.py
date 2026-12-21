"""As playlists públicas das contas ligadas da pessoa (contrato do player, I7): três respostas, ``listed``, ``empty`` e ``unavailable``.

YouTube: a página de playlists do canal, pelo yt-dlp que o bot já usa, em threads próprias e com uma listagem por pessoa: uma extração que
trava segura a vaga dela, e não o resto do bot (PT-25). Spotify: o leitor do perfil público (``spotify_profile``), com os limites dele.
O que sai é só o nome e o link, montado pelo bot e já aceito por ``rules/player_links``. O log leva só o tipo da falha, nunca a conta.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import Executor, ThreadPoolExecutor
from typing import Any, NamedTuple, Optional

from yt_dlp.utils import DownloadError

from empiremuse.player.seats import Seats
from empiremuse.rules.node_links import YOUTUBE as YOUTUBE_SOURCE
from empiremuse.rules.player_links import read_player_link
from empiremuse.rules.text import clean_track_name
from empiremuse.rules.user_connections import NAME_MAX, TYPES, YOUTUBE, Connection
from empiremuse.utils.expiring import ExpiringCache
from empiremuse.utils.music.audio_sources.spotify_profile import SpotifyProfileReader, Status
from empiremuse.utils.music.models import CustomYTDL

logger = logging.getLogger(__name__)

THREADS = 2
SOCKET_TIMEOUT_S = 5
WAIT_S = 15.0  # a espera pela vaga incluída
MAX_PLAYLISTS = 50
CACHE_TTL_S, FAILURE_TTL_S, CACHE_ENTRIES = 600, 60, 50
PROFILES_KNOWN = 256  # o tamanho do cache do leitor do Spotify
_NO_TAB = "does not have a playlists tab"  # como o yt-dlp diz que o canal não tem nenhuma playlist à mostra

_THREADS = ThreadPoolExecutor(max_workers=THREADS, thread_name_prefix="linked-lists")


class ListedPlaylist(NamedTuple):
    name: str
    url: str


class Listing(NamedTuple):
    status: Status
    playlists: tuple[ListedPlaylist, ...] = ()


UNAVAILABLE = Listing(Status.UNAVAILABLE)
EMPTY = Listing(Status.EMPTY)

Extract = Callable[[str], Any]


class _Silent:
    """O yt-dlp escreve o erro na saída de erros mesmo com ``quiet``, e ele traz o id do canal."""

    def debug(self, _message: str) -> None: ...

    info = warning = error = debug


def channel_extractor(pool: Any) -> Extract:
    """O yt-dlp do bot (``pool.ytdl``) com prazo por conexão, sem repetir e só com o que a tela mostra. Roda numa thread."""

    def extract(url: str) -> Any:
        options = {
            "socket_timeout": SOCKET_TIMEOUT_S,
            "extractor_retries": 0,
            "playlist_items": f"1-{MAX_PLAYLISTS}",
            "logger": _Silent(),
        }
        with CustomYTDL({**pool.ytdl.params, **options}) as ytdl:
            return ytdl.extract_info(url, download=False)

    return extract


def read_channel(info: Any) -> Listing:
    """O que o yt-dlp achou no canal (texto de fora): só playlist do YouTube, com o link montado de novo do id dela."""
    entries = info.get("entries") if isinstance(info, dict) else None
    if not isinstance(entries, list):
        return UNAVAILABLE
    found: dict[str, ListedPlaylist] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        link, name = read_player_link(entry.get("url")), clean_track_name(entry.get("title"), 1, NAME_MAX)
        if link is None or name is None or link.source != YOUTUBE_SOURCE or "/playlist?" not in link.url:
            continue
        found.setdefault(link.url, ListedPlaylist(name, link.url))
        if len(found) == MAX_PLAYLISTS:
            break
    if entries and not found:
        return UNAVAILABLE
    return Listing(Status.LISTED, tuple(found.values())) if found else EMPTY


class LinkedLists:
    def __init__(
        self,
        extract: Extract,
        spotify: Callable[[], SpotifyProfileReader],
        *,
        clock: Callable[[], float] = time.monotonic,
        threads: Executor = _THREADS,
        wait_s: float = WAIT_S,
    ) -> None:
        self._extract, self._spotify, self._threads, self._wait_s = extract, spotify, threads, wait_s
        self._seats = Seats(THREADS, 1)
        # por pessoa, e não por canal: apagar os dados dela não precisa saber qual é o canal
        self._read: ExpiringCache[int, Listing] = ExpiringCache(CACHE_ENTRIES, CACHE_TTL_S, timer=clock)
        self._failed: ExpiringCache[int, Listing] = ExpiringCache(CACHE_ENTRIES, FAILURE_TTL_S, timer=clock)
        self._profiles: ExpiringCache[int, str] = ExpiringCache(PROFILES_KNOWN, CACHE_TTL_S, timer=clock)
        self._jobs: dict[tuple[int, str], asyncio.Task[Listing]] = {}

    async def read(self, person: int, connection: Connection) -> Optional[Listing]:
        """``None``: a conta foi desligada, ou os dados da pessoa apagados, no meio da leitura. Duas abas dividem a mesma leitura."""
        key = (person, connection.type)
        if (task := self._jobs.get(key)) is None:
            reading = self._youtube if connection.type == YOUTUBE else self._spotify_profile
            task = self._start(key, reading(person, connection.id))
        await asyncio.wait({task})
        return None if task.cancelled() else task.result()

    def _start(self, key: tuple[int, str], reading: Coroutine[Any, Any, Listing]) -> asyncio.Task[Listing]:
        task = self._jobs[key] = asyncio.get_running_loop().create_task(reading)

        def ended(done: asyncio.Task[Listing]) -> None:
            if self._jobs.get(key) is done:
                del self._jobs[key]

        task.add_done_callback(ended)
        return task

    async def _youtube(self, person: int, channel: str) -> Listing:
        if (known := self._read.get(person) or self._failed.get(person)) is not None:
            return known
        url = f"https://www.youtube.com/channel/{channel}/playlists"
        running: list[asyncio.Future[Any]] = []
        try:
            async with asyncio.timeout(self._wait_s), self._seats.hold(person, running):
                asked = asyncio.get_running_loop().run_in_executor(self._threads, lambda: self._extract(url))
                asked.add_done_callback(lambda ended: ended.cancelled() or ended.exception())  # quem desistiu não a lê
                running.append(asked)
                await asyncio.wait({asked})  # não cancela: a thread não para no meio, e a vaga só volta com ela
                listing = read_channel(asked.result())
        except TimeoutError:
            listing = self._failure("timeout")
        except DownloadError as error:
            listing = EMPTY if _NO_TAB in str(error) else self._failure(type(error).__name__)
        except Exception as error:  # noqa: BLE001 - a mensagem traz o canal: só o tipo vai ao log
            listing = self._failure(type(error).__name__)
        (self._failed if listing.status is Status.UNAVAILABLE else self._read)[person] = listing
        return listing

    @staticmethod
    def _failure(reason: str) -> Listing:
        logger.warning("YouTube: playlists de um canal ligado não obtidas (%s).", reason)
        return UNAVAILABLE

    async def _spotify_profile(self, person: int, profile_id: str) -> Listing:
        self._profiles[person] = profile_id
        profile = await self._spotify().read(profile_id, person)
        # de novo: o leitor guardou o perfil agora, e o apagamento precisa achá-lo até ele vencer
        self._profiles[person] = profile_id
        return Listing(profile.status, tuple(ListedPlaylist(p.name, p.url) for p in profile.playlists))

    def forget_user(self, person: int) -> None:
        for type_ in TYPES:
            self.forget(person, type_)

    def forget(self, person: int, type_: str) -> None:
        """A conta mudou, saiu ou os dados foram apagados: para a leitura em curso e descarta o que estava guardado."""
        if (task := self._jobs.pop((person, type_), None)) is not None:  # um pedido novo não se junta a ela
            task.cancel()
        if type_ == YOUTUBE:
            self._read.forget(person)
            self._failed.forget(person)
            return
        profile_id = self._profiles.get(person)
        self._profiles.forget(person)
        if profile_id is not None:
            self._spotify().forget(profile_id)

    def forget_all(self) -> None:
        for person in {who for who, _type in self._jobs} | set(self._profiles):
            self.forget_user(person)
        for kept in (self._read, self._failed, self._profiles):
            kept.clear()
