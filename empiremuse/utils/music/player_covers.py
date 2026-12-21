"""As capas do player no painel e na Activity: WebP de 96 e 480, numa fila que cede a vez à da Jukebox (PT-24). Nunca levanta.

Reaproveita da Jukebox (``covers.py``) a lista de hosts, a busca com o endereço fixado e os tetos, e o processo isolado; nada mais é
dividido: as duas buscas, a conversão, o cache e as falhas daqui são próprios, e tanto a busca quanto a conversão esperam enquanto a
Jukebox tem capa em voo. Os dois tamanhos saem de um processo só, e cada URL é buscada uma vez. O processo principal nunca abre a
imagem: confere os tamanhos e a assinatura do WebP. Quem diz se a pessoa pode ver a capa é quem chama; daqui não sai URL nenhuma.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import NamedTuple, Optional

import aiohttp
import yarl
from cachetools import LRUCache, TTLCache

from empiremuse.rules.cover import (
    COVER_FAILURE_ENTRIES,
    COVER_FAILURE_TTL_S,
    COVER_FORMATS,
    COVER_TOTAL_TIMEOUT_S,
    MIB,
    HostRule,
    host_allowed,
)
from empiremuse.utils import sandbox
from empiremuse.utils.music.cover_fetch import CoverError, CoverFetcher, cover_url
from empiremuse.utils.music.covers import Fetch, cover_key, jukebox_quiet, run_worker
from empiremuse.utils.radio.logo import detect_format

logger = logging.getLogger(__name__)

SIDES = (96, 480)  # a ordem em que o processo filho os escreve
CACHE_BYTES = 32 * MIB
WEBP_MAX_BYTES = MIB  # os dois tamanhos juntos
FETCHES = 2
FLIGHTS_MAX = 64  # buscando ou na fila; acima disso a tela tenta de novo
WAIT_S = 8.0
_LENGTH_BYTES = 4

Images = tuple[bytes, ...]
Convert = Callable[[str, bytes], Awaitable[Images]]


class Cover(NamedTuple):
    """``webp`` ou ``None`` (sem capa). ``pending``: ainda pode chegar."""

    webp: Optional[bytes] = None
    pending: bool = False


def _is_webp(data: bytes) -> bool:
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP" and int.from_bytes(data[4:8], "little") + 8 == len(data)


def split_images(out: bytes) -> Images:
    """As imagens que o processo filho escreveu, cada uma com o tamanho na frente."""
    images, rest = [], out
    while rest:
        size = int.from_bytes(rest[:_LENGTH_BYTES], "big")
        images.append(rest[_LENGTH_BYTES : _LENGTH_BYTES + size])
        rest = rest[_LENGTH_BYTES + size :]
    if len(images) != len(SIDES) or not all(map(_is_webp, images)):
        raise CoverError("decode")
    return tuple(images)


async def convert_in_worker(fmt: str, data: bytes) -> Images:
    return split_images(await run_worker((fmt, "web"), data, max_out=WEBP_MAX_BYTES))


class PlayerCovers:
    def __init__(
        self,
        hosts: HostRule,
        *,
        fetch: Optional[Fetch] = None,
        convert: Convert = convert_in_worker,
        quiet: Callable[[], Awaitable[None]] = jukebox_quiet,
        clock: Callable[[], float] = time.monotonic,
        ready: Optional[Callable[[], bool]] = None,
        wait_s: float = WAIT_S,
    ) -> None:
        self._hosts, self._fetch, self._convert = hosts, fetch or CoverFetcher(hosts), convert
        self._quiet, self._wait_s = quiet, wait_s
        self._ready = ready or (lambda: sandbox.may_spawn(logger))
        self._cache: LRUCache[bytes, Images] = LRUCache(CACHE_BYTES, getsizeof=lambda images: sum(map(len, images)))
        self._misses: TTLCache[bytes, bool] = TTLCache(COVER_FAILURE_ENTRIES, COVER_FAILURE_TTL_S, timer=clock)
        self._flights: dict[bytes, asyncio.Task[Optional[Images]]] = {}
        self._slots, self._one_conversion = asyncio.Semaphore(FETCHES), asyncio.Lock()

    @property
    def cached_bytes(self) -> int:
        return int(self._cache.currsize)

    async def webp(self, raw: object, side: int) -> Cover:
        """A capa de ``raw`` (a URL que o nó deu à faixa) com até ``side`` pixels de lado, esperada até o prazo."""
        url = cover_url(raw)
        if url is None or not host_allowed(self._hosts, url.raw_host or ""):
            return Cover()
        key, at = cover_key(str(url)), SIDES.index(side)
        if (images := self._cache.get(key)) is not None:
            return Cover(images[at])
        if key in self._misses:
            return Cover()
        flight = self._flights.get(key)
        if flight is None:
            if not self._ready():
                return Cover()
            if len(self._flights) >= FLIGHTS_MAX:
                return Cover(pending=True)
            flight = self._flights[key] = asyncio.get_running_loop().create_task(self._load(key, url))
            flight.add_done_callback(lambda _done: self._flights.pop(key, None))
        await asyncio.wait({flight}, timeout=self._wait_s)  # quem pediu pode ir embora: a busca segue para o cache
        if not flight.done():
            return Cover(pending=True)
        images = None if flight.cancelled() else flight.result()
        return Cover(images[at]) if images is not None else Cover()

    async def _load(self, key: bytes, url: yarl.URL) -> Optional[Images]:
        try:
            async with self._slots:  # até o fim da conversão: no máximo dois corpos na memória
                await self._quiet()
                body = await asyncio.wait_for(self._fetch(url), COVER_TOTAL_TIMEOUT_S + 1)
                if (fmt := detect_format(body[:16])) not in COVER_FORMATS:
                    raise CoverError("format")
                async with self._one_conversion:
                    await self._quiet()
                    images = await self._convert(fmt, body)
        except CoverError as error:
            return self._failed(key, error.code)
        except TimeoutError:
            return self._failed(key, "deadline")
        except OSError, aiohttp.ClientError:
            return self._failed(key, "network")
        except Exception:  # noqa: BLE001 - quem pede nunca vê exceção; só o código fixo vai ao log
            return self._failed(key, "internal")
        self._cache[key] = images
        return images

    def _failed(self, key: bytes, code: str) -> None:
        self._misses[key] = True
        logger.warning("Capa do player sem imagem (%s)", code)  # nunca a URL

    async def aclose(self) -> None:
        """No encerramento: cancela o que está em voo e espera (cada processo filho é morto e coletado)."""
        flights = list(self._flights.values())
        for flight in flights:
            flight.cancel()
        await asyncio.gather(*flights, return_exceptions=True)
