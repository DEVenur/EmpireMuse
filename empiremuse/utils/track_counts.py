"""As mais tocadas no bot inteiro (contrato do player, I8): conta no fim da faixa, guarda em ``global.track_counts`` e lê a lista.

O banco recebe só fatos da música e o dia em UTC. O servidor em que ela tocou fica só na memória, para somar no máximo 1 por música e dia,
e some à meia-noite UTC. O log leva só o tipo da falha: nunca a música, o servidor nem quantas vezes (PT-35). Na dúvida não conta: uma
call privada ou desconhecida em qualquer momento da faixa a deixa de fora. As escondidas pelo dono (``global.track_hidden``) saem na
leitura, na hora (PT-36).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any, NamedTuple, Optional

from empiremuse.player.saved import item_of
from empiremuse.rules.erasure import GLOBAL_DB
from empiremuse.rules.track_counts import (
    KEEP_DAYS,
    WINDOW_DAYS,
    day_of,
    days_before,
    doc_id,
    expires_at,
    heard_enough,
    is_key,
    next_day_in,
    public_link,
    ranked,
    shown,
    song_key,
    to_doc,
)
from empiremuse.rules.user_playlists import Item
from empiremuse.utils.jukebox_panel import player_call_is_private

logger = logging.getLogger(__name__)

COUNTS_DB = "track_counts"
HIDDEN_DB = "track_hidden"
RANKED_FOR_S = 600.0
CLOSE_WAIT_S = 5.0
MIDNIGHT_SLACK_S = 1.0


class CountsUnavailable(Exception):
    """O banco falhou."""


class Hidden(NamedTuple):
    key: str
    url: str


class _Heard:
    """Uma faixa tocando agora numa call pública, e por quanto tempo (sem as pausas)."""

    __slots__ = ("song", "_clock", "_since", "_total")

    def __init__(self, song: Item, clock: Callable[[], float], *, paused: bool) -> None:
        self.song, self._clock, self._total = song, clock, 0.0
        self._since: Optional[float] = None if paused else clock()

    def set_paused(self, paused: bool) -> None:
        if paused == (self._since is None):
            return
        if self._since is not None:
            self._total += self._clock() - self._since
        self._since = None if paused else self._clock()

    def seconds(self) -> float:
        return self._total + (self._clock() - self._since if self._since is not None else 0.0)


def in_public_call(bot: Any, player: Any) -> bool:
    """``@everyone`` vê e entra na call em que o bot está agora? Sem como saber, não."""
    try:
        guild = bot.get_guild(player.guild_id)
        if guild is None or getattr(guild, "unavailable", False) or not bot.gateway_up(player.guild_id):
            return False
        return not player_call_is_private(player)
    except Exception as error:  # noqa: BLE001 - desconhecida conta como privada; só o tipo vai ao log
        logger.warning("Mais tocadas: call não lida (%s)", type(error).__name__)
        return False


def countable(bot: Any, player: Any, track: Any) -> Optional[Item]:
    """A ficha da faixa, com a chave no lugar do id, se foi uma pessoa que a pediu e o link é público; ``None`` para rádio, ao vivo,
    autoplay, áudio direto e link secreto."""
    if track is None or any(getattr(player, name, None) for name in ("radio_id", "radio_mode", "radio_custom")):
        return None
    if track.is_stream or track.autoplay or not track.requester or track.requester == bot.user.id:
        return None
    link = public_link(track.uri)
    song = item_of(track) if link is not None else None
    return replace(song, item_id=song_key(link)) if link is not None and song is not None else None


class TrackCounts:
    def __init__(
        self,
        pool: Any,
        *,
        enabled: bool,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.enabled = enabled
        self._pool, self._clock, self._wall_clock = pool, clock, wall_clock
        self._playing: dict[tuple[int, int], _Heard] = {}  # (bot, servidor)
        self._day = ""
        self._counted: set[tuple[int, str]] = set()  # (servidor, música) do dia: só aqui, nunca em log nem diagnóstico
        self._midnight: Optional[asyncio.TimerHandle] = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._indexed = False
        self._reading = asyncio.Lock()
        self._ranked: Optional[tuple[Item, ...]] = None
        self._ranked_at = 0.0
        self._hidden: frozenset[str] = frozenset()

    # ------------------------------------------------------------------ a faixa que toca (síncrono, nunca levanta)

    def playback_started(self, bot: Any, player: Any, track: Any) -> None:
        if not self.enabled:
            return
        self.playback_ended(bot, player)  # a anterior, se o fim dela não chegou
        try:
            song = countable(bot, player, track)
            if song is not None and in_public_call(bot, player):
                self._playing[bot.user.id, player.guild_id] = _Heard(song, self._clock, paused=bool(player.paused))
        except Exception as error:  # noqa: BLE001 - a contagem nunca derruba o player
            logger.warning("Mais tocadas: início da faixa não lido (%s)", type(error).__name__)

    def playback_paused(self, bot: Any, player: Any, paused: bool) -> None:
        if (heard := self._playing.get((bot.user.id, player.guild_id))) is not None:
            heard.set_paused(paused)

    def playback_ended(self, bot: Any, player: Any) -> None:
        heard = self._playing.pop((bot.user.id, player.guild_id), None)
        if heard is None or not heard_enough(heard.seconds(), heard.song.duration_ms or 0):
            return
        if in_public_call(bot, player):
            self._count(player.guild_id, heard.song)

    def call_changed(self, bot: Any, guild_id: int) -> None:
        """As permissões da call mudaram, ou o bot mudou de call: a faixa que toca deixa de contar, sem olhar como a call ficou. Uma
        mudança e a volta dela chegam juntas, e o cache já mostraria só a volta."""
        self._playing.pop((bot.user.id, guild_id), None)

    def shard_lost(self, bot: Any, shard_id: int) -> None:
        """Com o shard fora, uma mudança nas calls dele pode nunca chegar: as faixas que tocam nele deixam de contar."""
        shards = bot.shard_count or 1
        for bot_id, guild_id in list(self._playing):
            if bot_id == bot.user.id and (guild_id >> 22) % shards == shard_id:
                del self._playing[bot_id, guild_id]

    # ------------------------------------------------------------------ gravação

    def _count(self, guild_id: int, song: Item) -> None:
        self._turn_day()
        if (guild_id, song.item_id) in self._counted:
            return
        self._counted.add((guild_id, song.item_id))
        self._spawn(self._save(self._day, song))

    def _turn_day(self) -> None:
        """Num dia novo esquece quem já contou; o relógio marcado para a meia-noite faz o mesmo quando nada toca."""
        now = self._wall_clock()
        if (today := day_of(now)) != self._day:
            self._day = today
            self._counted.clear()
            self._spawn(self._prune(today))
        if self._midnight is not None:
            self._midnight.cancel()
        wait = next_day_in(now) + MIDNIGHT_SLACK_S
        self._midnight = asyncio.get_running_loop().call_later(wait, self._turn_day)

    def _spawn(self, job: Coroutine[Any, Any, None], loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        task = (loop or asyncio.get_running_loop()).create_task(job)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _save(self, day: str, song: Item) -> None:
        """A que falha se perde: tentar de novo poderia contar a mesma duas vezes."""
        try:
            await self._index()
            await self._ask("add_one", doc_id(day, song.item_id), to_doc(song, day), expire_at=expires_at(day))
        except CountsUnavailable:
            pass  # já registrado

    async def _index(self) -> None:
        if not self._indexed:
            await self._ask("ensure_ttl_index", "expire_at")
            await self._ask("ensure_index", "day")
            self._indexed = True

    async def _prune(self, today: str) -> None:
        """O que passou de ``KEEP_DAYS`` dias. No MongoDB o índice TTL já apaga; o banco local depende daqui."""
        old = {"day": {"$lt": days_before(today, KEEP_DAYS - 1)}}
        try:
            docs = await self._ask("query_data", filter=old, projection={"_id": 1})
            await self._ask("delete_many", [doc["_id"] for doc in docs])
        except CountsUnavailable:
            pass  # já registrado; o próximo dia tenta de novo

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """Na subida: a poda roda mesmo com a contagem desligada, para o que já foi contado não passar do prazo."""
        self._spawn(self._prune(day_of(self._wall_clock())), loop)

    async def aclose(self) -> None:
        """No encerramento: espera o que está sendo gravado."""
        if self._midnight is not None:
            self._midnight.cancel()
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=CLOSE_WAIT_S)

    # ------------------------------------------------------------------ a lista

    async def top(self) -> tuple[Item, ...]:
        """As mais tocadas, na ordem (``item_id`` é a chave). A soma vale por ``RANKED_FOR_S``; as escondidas saem a cada leitura."""
        async with self._reading:
            if self._ranked is None or self._clock() - self._ranked_at >= RANKED_FOR_S:
                await self._read()
            return shown(self._ranked or (), self._hidden)

    async def _read(self) -> None:
        today = day_of(self._wall_clock())
        window = {"day": {"$gte": days_before(today, WINDOW_DAYS - 1)}}
        docs = await self._ask("query_data", filter=window)
        # sem a lista de escondidas não há lista: uma música escondida nunca volta por uma falha do banco
        self._hidden = frozenset(row.key for row in await self._hidden_rows())
        self._ranked, self._ranked_at = ranked(docs, today), self._clock()

    # ------------------------------------------------------------------ as escondidas pelo dono

    async def hidden(self) -> list[Hidden]:
        return await self._hidden_rows()

    async def hide(self, song: Hidden) -> None:
        async with self._reading:
            await self._ask("update_data", song.key, {"url": song.url}, db_name=HIDDEN_DB, cached=False)
            self._hidden |= {song.key}

    async def show(self, key: str) -> bool:
        """``False`` se ela não estava escondida."""
        async with self._reading:
            removed = await self._ask("delete_many", [key], db_name=HIDDEN_DB)
            self._hidden -= {key}
            return bool(removed)

    async def _hidden_rows(self) -> list[Hidden]:
        rows = await self._ask("query_data", db_name=HIDDEN_DB)
        return [Hidden(row["_id"], str(row.get("url") or "")) for row in rows if is_key(row.get("_id"))]

    def forget_all(self) -> None:
        """O ``hardreset``: o banco foi apagado, e o que estava na memória também sai."""
        self._playing.clear()
        self._counted.clear()
        self._ranked = None

    async def _ask(self, method: str, *args: Any, db_name: str = COUNTS_DB, **kwargs: Any) -> Any:
        try:
            return await getattr(self._pool.database, method)(*args, db_name=db_name, collection=GLOBAL_DB, **kwargs)
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
            logger.warning("Mais tocadas: o banco falhou em %s (%s)", method, type(error).__name__)
            raise CountsUnavailable from error


def hidden_target(text: str) -> Optional[Hidden]:
    """A música que o dono quer esconder ou mostrar: o link dela ou a chave."""
    text = text.strip().strip("<>")
    if is_key(text):
        return Hidden(text, "")
    link = public_link(text)
    return Hidden(song_key(link), link.url) if link is not None else None
