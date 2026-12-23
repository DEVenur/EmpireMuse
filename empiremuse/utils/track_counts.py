"""As mais tocadas no bot inteiro (contrato do player, I8): conta no fim da faixa, guarda em ``global.track_counts`` e lê a lista.

O banco recebe só fatos da música e o dia em UTC. O servidor em que ela tocou fica só na memória, para somar no máximo 1 por música e dia,
e some à meia-noite UTC. O log leva só o tipo da falha: nunca a música, o servidor nem quantas vezes (PT-35). Quem decide se a faixa foi
ouvida é ``heard_now``, no início, a cada mudança na call e no fim; na dúvida não conta. A lista é a dos dias já fechados, somada uma vez
por dia; as escondidas pelo dono (``global.track_hidden``) saem na leitura, na hora (PT-36).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any, NamedTuple, Optional

from empiremuse.player.saved import item_of
from empiremuse.player.votes import call_listeners
from empiremuse.rules.erasure import GLOBAL_DB
from empiremuse.rules.track_counts import (
    KEEP_DAYS,
    SHOWN_FROM,
    WINDOW_DAYS,
    day_of,
    days_before,
    doc_id,
    expires_at,
    heard_enough,
    is_key,
    next_day_in,
    public_link,
    ranking,
    read_songs,
    shown,
    song_key,
    to_doc,
)
from empiremuse.rules.user_playlists import Item
from empiremuse.utils.jukebox_panel import player_call_is_private

logger = logging.getLogger(__name__)

COUNTS_DB = "track_counts"
HIDDEN_DB = "track_hidden"
CLOSE_WAIT_S = 5.0
MIDNIGHT_SLACK_S = 1.0
PRUNE_CHUNK = 500  # documentos por gravação da poda
SONG_FIELDS = dict.fromkeys(("source", "title", "author", "duration_ms", "url", "cover_url"), 1)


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


def heard_now(bot: Any, player: Any, *, without: Optional[int] = None) -> bool:
    """A regra única: o nó está tocando, o bot pode ser ouvido (nem mudo pelo servidor, nem suprimido no palco) e pelo menos uma pessoa
    ouve (nem bot, nem ensurdecida), numa call que ``@everyone`` vê e em que entra. Sem como saber, não. ``without``: alguém que deixou de
    ouvir, mesmo que o cache já mostre a volta dele."""
    try:
        guild = bot.get_guild(player.guild_id)
        if guild is None or getattr(guild, "unavailable", False) or not bot.gateway_up(player.guild_id):
            return False
        if player.auto_pause or not player.node.is_available:
            return False
        voice = guild.me.voice
        if voice is None or voice.mute or voice.suppress:
            return False
        return not player_call_is_private(player) and any(
            not each.deafened and each.user_id != without for each in call_listeners(player) or ()
        )
    except Exception as error:  # noqa: BLE001 - desconhecida conta como não ouvida; só o tipo vai ao log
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
        self._wipes = 0  # quantos ``hardreset``: o que começou antes de um não deixa nada depois dele
        self._holds = 0  # quantos ``hardreset`` estão apagando: com algum, nada novo vai ao banco
        self._ranked: tuple[Item, ...] = ()
        self._ranked_day = ""
        self._hidden: frozenset[str] = frozenset()

    # ------------------------------------------------------------------ a faixa que toca (síncrono, nunca levanta)

    def playback_started(self, bot: Any, player: Any, track: Any) -> None:
        if not self.enabled:
            return
        self.playback_ended(bot, player)  # a anterior, se o fim dela não chegou
        try:
            song = countable(bot, player, track)
            # retomada do meio (outro nó, reinício, volta da economia de recursos): o que tocou antes não é conhecido
            if song is not None and player.sent_from == 0 and heard_now(bot, player):
                self._playing[bot.user.id, player.guild_id] = _Heard(song, self._clock, paused=bool(player.paused))
        except Exception as error:  # noqa: BLE001 - a contagem nunca derruba o player
            self._give_up(player, "início", error)

    def playback_paused(self, bot: Any, player: Any, paused: bool) -> None:
        try:
            if (heard := self._playing.get((bot.user.id, player.guild_id))) is not None:
                heard.set_paused(paused)
        except Exception as error:  # noqa: BLE001 - a contagem nunca derruba o player
            self._give_up(player, "pausa", error)

    def playback_ended(self, bot: Any, player: Any) -> None:
        try:
            heard = self._playing.pop((bot.user.id, player.guild_id), None)
            if heard is None or not heard_enough(heard.seconds(), heard.song.duration_ms or 0):
                return
            if heard_now(bot, player):
                self._count(player.guild_id, heard.song)
        except Exception as error:  # noqa: BLE001 - a contagem nunca derruba o player
            self._give_up(player, "fim", error)

    def _give_up(self, player: Any, moment: str, error: Exception) -> None:
        """A contagem falhou: a faixa que toca neste servidor não conta."""
        guild_id = getattr(player, "guild_id", None)
        for key in [key for key in self._playing if key[1] == guild_id]:
            del self._playing[key]
        logger.warning("Mais tocadas: %s da faixa não lido (%s)", moment, type(error).__name__)

    def listeners_changed(self, bot: Any, guild_id: int, *, stopped: Optional[int] = None) -> None:
        """Alguém entrou, saiu ou se ensurdeceu na call, ou o bot ficou mudo nela: sem ninguém ouvindo, a faixa que toca deixa de contar.
        ``stopped``: quem deixou de ouvir neste evento não conta, mesmo que o cache já mostre a volta dele."""
        if (bot.user.id, guild_id) not in self._playing:
            return
        player = bot.music.players.get(guild_id)
        if player is None or not heard_now(bot, player, without=stopped):
            self.call_changed(bot, guild_id)

    def node_lost(self, bot: Any, node: Any) -> None:
        """O nó de áudio caiu, e o fim das faixas dele não chega: elas deixam de contar."""
        for guild_id in list(node.players):
            self.call_changed(bot, guild_id)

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
        if self._holds or (guild_id, song.item_id) in self._counted:
            return
        self._counted.add((guild_id, song.item_id))
        self._spawn(self._save(self._day, song, self._wipes))

    def _turn_day(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        """Num dia novo esquece quem já contou e poda; o relógio marcado para a meia-noite faz o mesmo quando nada toca."""
        now = self._wall_clock()
        if (today := day_of(now)) != self._day:
            self._day = today
            self._counted.clear()
            self._spawn(self._prune(today), loop)
        if self._midnight is not None:
            self._midnight.cancel()
        wait = next_day_in(now) + MIDNIGHT_SLACK_S
        self._midnight = (loop or asyncio.get_running_loop()).call_later(wait, self._turn_day)

    def _spawn(self, job: Coroutine[Any, Any, None], loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        task = (loop or asyncio.get_running_loop()).create_task(job)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _save(self, day: str, song: Item, wipes: int) -> None:
        """A que falha se perde: tentar de novo poderia contar a mesma duas vezes. A que começou antes de um ``hardreset`` não grava."""
        try:
            await self._index()
            if wipes != self._wipes:
                return
            await self._ask("add_one", doc_id(day, song.item_id), to_doc(song, day), expire_at=expires_at(day))
        except CountsUnavailable:
            pass  # já registrado

    async def _index(self) -> None:
        if not self._indexed:
            wipes = self._wipes
            await self._ask("ensure_ttl_index", "expire_at")
            await self._ask("ensure_index", "day")
            self._indexed = wipes == self._wipes

    async def _prune(self, today: str) -> None:
        """O que passou de ``KEEP_DAYS`` dias. No MongoDB o índice TTL já apaga; o banco local depende daqui."""
        old = {"day": {"$lt": days_before(today, KEEP_DAYS - 1)}}
        try:
            docs = await self._ask("query_data", filter=old, projection={"_id": 1})
            ids = [doc["_id"] for doc in docs]
            for start in range(0, len(ids), PRUNE_CHUNK):
                await self._ask("delete_many", ids[start : start + PRUNE_CHUNK])
                await asyncio.sleep(0)  # o banco local apaga no laço de eventos: os outros entram entre os lotes
        except CountsUnavailable:
            pass  # já registrado; o próximo dia tenta de novo

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """Na subida e a cada meia-noite a poda roda, mesmo com a contagem desligada, para o que já foi contado não passar do prazo."""
        self._turn_day(loop)

    async def aclose(self) -> None:
        """No encerramento: espera o que está sendo gravado, até ``CLOSE_WAIT_S``; o que passou disso é cancelado."""
        if self._midnight is not None:
            self._midnight.cancel()
        if self._tasks:
            _, late = await asyncio.wait(set(self._tasks), timeout=CLOSE_WAIT_S)
            for task in late:
                task.cancel()
            await asyncio.gather(*late, return_exceptions=True)

    # ------------------------------------------------------------------ a lista

    async def top(self) -> tuple[Item, ...]:
        """As mais tocadas, na ordem (``item_id`` é a chave). A ordem é uma por dia UTC; as escondidas saem a cada leitura."""
        async with self._reading:
            if self._ranked_day != (today := day_of(self._wall_clock())):
                await self._read(today)
            return shown(self._ranked, self._hidden)

    async def _read(self, today: str) -> None:
        wipes = self._wipes
        rows = await self._ask("sum_days", first=days_before(today, WINDOW_DAYS), before=today, at_least=SHOWN_FROM)
        order = ranking({row["_id"]: row["n"] for row in rows}, today)
        newest = {row["_id"]: row["newest"] for row in rows}
        wanted = {"_id": {"$in": [newest[key] for key in order]}}
        docs = await self._ask("query_data", filter=wanted, projection=SONG_FIELDS)
        # sem a lista de escondidas não há lista: uma música escondida nunca volta por uma falha do banco
        hidden = frozenset(row.key for row in await self._hidden_rows())
        if wipes == self._wipes:
            self._ranked, self._ranked_day, self._hidden = read_songs(order, docs), today, hidden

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

    async def hold(self) -> None:
        """O ``hardreset``, antes de apagar: o que ainda não chegou ao banco não grava mais, nada novo é contado até o ``release`` dele, e
        o que já está gravando termina antes, para o apagamento levar tudo. Sem prazo: o apagamento espera o mesmo banco. Cada ``hold``
        tem um ``release``, mesmo cancelado; com dois ``hardreset`` juntos, a contagem só volta quando os dois terminam."""
        self._holds += 1
        self._wipes += 1
        while self._tasks:
            await asyncio.wait(set(self._tasks))

    def release(self) -> None:
        """O fim de um ``hold``, com ou sem sucesso."""
        self._holds = max(0, self._holds - 1)

    def forget_all(self) -> None:
        """O ``hardreset``: o banco foi apagado, e o que estava na memória também sai."""
        self._playing.clear()
        self._counted.clear()
        self._ranked, self._ranked_day = (), ""
        self._indexed = False  # os índices foram com a coleção
        self._wipes += 1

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
