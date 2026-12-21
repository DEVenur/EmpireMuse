"""A única porta do bot para a API pública do Deezer (sem chave): buscas por nome, listas de parecidas, paradas, gêneros e estações de artistas.

- **Taxa:** 5 perguntas por segundo, 4 ao mesmo tempo, na ordem de ``Turn``; uma das 4 vagas é só do autoplay, para um Deezer lento não o
  pôr na fila atrás das buscas da tela. As listas em segundo plano (``Turn.REFRESH``) usam no máximo 1 por segundo
  e 3 das 4 vagas: por mais rádios que renovem as listas, quem toca agora acha a porta livre.
- **Descanso:** um erro de rede, 5xx, 429 ou de limite do Deezer para TODAS as perguntas por ``REST_S``, venha de onde vier. O autoplay e a tela não
  esperam (valem as memórias de quem chama); as listas esperam o fim, para uma falha só não esvaziar uma estação. Se a primeira pergunta depois do
  descanso falha também, o Deezer está fora: aí nem as listas esperam, senão uma estação de 25 listas levaria meia hora para desistir.

Fora daqui: links e buscas que uma pessoa pede. O log leva só o tipo da falha.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any

import aiohttp

from empiremuse.rules.radio_hits import artist_key
from empiremuse.utils.bounded_json import read_json
from empiremuse.utils.turns import POLL_S, TokenBucket, Turn, Turns

logger = logging.getLogger(__name__)

DEEZER_URL = "https://api.deezer.com/"
PER_S = 5.0
AT_ONCE = 4
REFRESH_PER_S = 1.0
REFRESH_AT_ONCE = AT_ONCE - 1
REFRESH_WAIT_S = 90.0  # mais que um descanso
ANSWER_S, REFRESH_ANSWER_S = 5.0, 10.0
REST_S = 60.0
LIMIT_ERRORS = (4, 700)  # cota e serviço ocupado, que chegam com HTTP 200

Request = Callable[[str, Mapping[str, Any]], Awaitable[Any]]


def _number(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def most_known_artist(rows: list[Any], name: str) -> int | None:
    """Na resposta de ``search/artist``, o id do artista de mesmo nome com mais fãs; ``None`` se não há ninguém com esse nome."""
    same = [
        (_number(row.get("nb_fan")), _number(row.get("id")))
        for row in rows
        if isinstance(row, Mapping) and artist_key(str(row.get("name"))) == artist_key(name)
    ]
    return max(same)[1] or None if same else None


class DeezerDown(Exception):
    """O Deezer não respondeu: não se sabe se a música, o artista ou a lista existe."""


class DeezerBusy(DeezerDown):
    """Nada foi perguntado: a porta está em descanso ou a vez não chegou."""


async def _read(path: str, params: Mapping[str, Any]) -> Any:
    return await read_json(DEEZER_URL + path, params, REFRESH_ANSWER_S)


class _RefreshPace:
    """O balde das listas em segundo plano: conta também as que estão no ar."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._bucket = TokenBucket(REFRESH_PER_S, 1.0, clock=clock)
        self.asking = 0

    def try_acquire(self) -> bool:
        if self.asking >= REFRESH_AT_ONCE or not self._bucket.try_acquire():
            return False
        self.asking += 1
        return True


def _give_back(semaphore: asyncio.Semaphore, acquiring: asyncio.Future[bool]) -> None:
    """Quem desistiu no meio da espera: a vaga que chegou volta, a que não chegou deixa de ser pedida."""
    if acquiring.done() and not acquiring.cancelled():
        semaphore.release()
    else:
        acquiring.cancel()


class DeezerGate:
    def __init__(
        self,
        request: Request = _read,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._request, self._clock, self._sleep = request, clock, sleep
        self._turns = Turns(TokenBucket(PER_S, PER_S, clock=clock), sleep=sleep, monotonic=clock)
        self._send_tokens = TokenBucket(PER_S, PER_S, clock=clock)
        self._pace = _RefreshPace(clock)
        self._refreshes = Turns(self._pace, sleep=sleep, monotonic=clock)
        self._slots = asyncio.Semaphore(AT_ONCE)
        self._not_autoplay = asyncio.Semaphore(AT_ONCE - 1)
        self._rest_until = 0.0
        self._rests = 0  # descansos seguidos, sem nenhuma resposta no meio
        self._refresh_sent = float("-inf")  # a hora de saída da última lista em segundo plano

    async def ask(self, path: str, params: Mapping[str, Any], turn: Turn, wait_s: float) -> Mapping[str, Any]:
        """A resposta do Deezer. ``DeezerBusy``: em descanso, ou a vez não chegou em ``wait_s``. ``DeezerDown``: ele falhou ou recusou a pergunta."""
        deadline = self._clock() + wait_s
        if turn is not Turn.REFRESH:
            return await self._ask(path, params, turn, deadline)
        await self._wait_rest(turn, deadline)
        if not await self._refreshes.take(turn, max(0.0, deadline - self._clock())):
            raise DeezerBusy
        try:
            return await self._ask(path, params, turn, deadline)
        finally:
            self._pace.asking -= 1

    async def _ask(self, path: str, params: Mapping[str, Any], turn: Turn, deadline: float) -> Mapping[str, Any]:
        while True:
            await self._wait_rest(turn, deadline)
            if not await self._turns.take(turn, max(0.0, deadline - self._clock())):
                raise DeezerBusy
            async with self._slot(turn, deadline):
                await self._pace_send(turn, deadline)
                if not self._resting():  # a falha de outra pode ter aberto o descanso durante a espera
                    return await self._send(path, params, REFRESH_ANSWER_S if turn is Turn.REFRESH else ANSWER_S)

    def rest_left(self) -> float:
        """Quantos segundos faltam para o fim do descanso."""
        return max(0.0, self._rest_until - self._clock())

    async def _pace_send(self, turn: Turn, deadline: float) -> None:
        while True:
            now = self._clock()
            if now > deadline:
                raise DeezerBusy
            delay = self._refresh_sent + 1 / REFRESH_PER_S - now if turn is Turn.REFRESH else 0.0
            if delay <= 0 and self._send_tokens.try_acquire():
                if turn is Turn.REFRESH:
                    self._refresh_sent = now
                return
            if now >= deadline:
                raise DeezerBusy
            await self._sleep(min(delay if delay > 0 else POLL_S, deadline - now))

    @contextlib.asynccontextmanager
    async def _slot(self, turn: Turn, deadline: float) -> AsyncIterator[None]:
        """Uma vaga até o prazo de ``ask``; ``DeezerBusy`` se ela não abre a tempo. O tempo da resposta conta à parte."""
        semaphores = (self._slots,) if turn is Turn.AUTOPLAY else (self._not_autoplay, self._slots)
        taken: list[asyncio.Semaphore] = []
        try:
            for semaphore in semaphores:
                await self._take(semaphore, deadline)
                taken.append(semaphore)
            yield
        finally:
            for semaphore in reversed(taken):
                semaphore.release()

    async def _take(self, semaphore: asyncio.Semaphore, deadline: float) -> None:
        if not semaphore.locked():
            await semaphore.acquire()
            return
        acquiring = asyncio.ensure_future(semaphore.acquire())
        timer = asyncio.ensure_future(self._sleep(max(0.0, deadline - self._clock())))
        try:
            await asyncio.wait({acquiring, timer}, return_when=asyncio.FIRST_COMPLETED)
            if not acquiring.done():
                acquiring.cancel()
                await asyncio.wait({acquiring})  # a vaga que chegou junto com o prazo vale
        except BaseException:
            _give_back(semaphore, acquiring)
            raise
        finally:
            timer.cancel()
        if acquiring.cancelled():
            raise DeezerBusy

    def _resting(self) -> bool:
        return self.rest_left() > 0

    async def _wait_rest(self, turn: Turn, deadline: float) -> None:
        while self._resting():
            if turn is not Turn.REFRESH or self._rests > 1 or self._rest_until > deadline:
                raise DeezerBusy
            await self._sleep(self.rest_left())

    async def _send(self, path: str, params: Mapping[str, Any], answer_s: float) -> Mapping[str, Any]:
        try:
            async with asyncio.timeout(answer_s):
                data = await self._request(path, params)
        except aiohttp.ClientResponseError as error:
            raise self._failed(error, rest=error.status >= 500 or error.status == 429) from None
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            raise self._failed(error, rest=True) from None
        if not isinstance(data, Mapping):
            raise DeezerDown
        if error := data.get("error"):
            code = error.get("code") if isinstance(error, Mapping) else None
            raise self._failed(DeezerDown(), rest=code in LIMIT_ERRORS)
        self._rests = 0
        return data

    def _failed(self, error: Exception, *, rest: bool) -> DeezerDown:
        logger.warning("O Deezer falhou (%s)", type(error).__name__)
        if rest and not self._resting():
            self._rest_until = self._clock() + REST_S
            self._rests += 1
        return DeezerDown()
