# -*- coding: utf-8 -*-
"""A memória do gosto da call e a próxima música do autoplay, escolhida enquanto a de agora toca.

A memória (``taste``) vive só no player: nunca vai ao banco, ao log nem à API. ``queue_autoplay`` guarda no máximo **uma** música, a próxima de
verdade; um pedido, uma recusa ou a mudança de quem pediu e está na call a jogam fora.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any

from empiremuse.player.votes import call_listeners
from empiremuse.rules.group_taste import Asked, Taste, drop_song, forget_person, group_of, refuse, song_played
from empiremuse.rules.song_names import SongKey, song_key
from empiremuse.utils.music.models.helpers import logger
from empiremuse.utils.music.models.next_song import (
    FORGOTTEN,
    Choice,
    choose_song,
    chosen_by_bot,
    names_of,
    song_of,
    title_of,
)


def apply_group_taste(pool: Any) -> None:
    """Depois de recarregar a configuração: com ``GROUP_TASTE`` desligado, os players esquecem os pedidos que já guardavam."""
    for bot in pool.get_all_bots():
        for player in list(bot.music.players.values()):
            player.apply_group_taste()


class PlayerTasteMixin:
    taste: Taste = Taste()
    _request_tracks: Mapping[Asked, Any] = {}

    @property
    def asked_tracks(self) -> Mapping[SongKey, Any]:
        return {
            song_key(entry.song): self._request_tracks[entry]
            for entry in self.taste.asked
            if entry in self._request_tracks
        }

    taste_rng: random.Random = random.Random()  # o sorteio; os testes põem um com semente
    _suggestion_task: asyncio.Task | None = None
    _suggested_for: frozenset[int] = frozenset()  # o grupo para quem a próxima foi escolhida
    _last_started: str = ""  # a mesma faixa que recomeça (repetição, reconexão) conta uma vez
    _handed_over: Any = None  # a sugestão entregue que ainda não começou

    # ------------------------------------------------------------------ memória

    def people_here(self: Any) -> set[int] | None:
        """Quem está na call, ou ``None`` se não dá para saber."""
        listeners = call_listeners(self)
        return None if listeners is None else {listener.user_id for listener in listeners}

    def group_taste(self: Any) -> bool:
        """``GROUP_TASTE``: o pedido de cada pessoa pesa no gosto da call. Desligado, ninguém fica na memória e o autoplay parte só do que tocou."""
        return bool(self.bot.pool.config.get("GROUP_TASTE", False))

    def _remember(self: Any, track: Any) -> None:
        if (names := names_of(track)) is None:
            return
        asked_by = None
        forgotten = (track.info.get("extra") or {}).get(FORGOTTEN)
        if self.group_taste() and not forgotten and not chosen_by_bot(self, track) and song_of(track) is not None:
            asked_by = track.requester
        self.taste = song_played(self.taste, names, asked_by if isinstance(asked_by, int) else None)
        if isinstance(asked_by, int):
            self._request_tracks = {**self._request_tracks, self.taste.asked[-1]: track}
            self._keep_asked()

    def _keep_asked(self: Any) -> None:
        self._request_tracks = {
            entry: self._request_tracks[entry] for entry in self.taste.asked if entry in self._request_tracks
        }

    def song_started(self: Any, track: Any) -> None:
        """Uma música começou: entra na memória e, com a fila vazia, a próxima é escolhida agora."""
        if getattr(self, "radio_id", None) is not None:
            return  # a rádio 24 h tem a própria lista
        if track.unique_id != self._last_started:
            self._last_started = track.unique_id
            self._remember(track)
        self.renew_suggestion()

    def song_resumed(self: Any, track: Any) -> None:
        """A música de antes do reinício continua: entra na memória, e a sugestão que a sessão trouxe fica."""
        self._last_started = track.unique_id
        self._handed_over = None  # a retomada sem música pega a sugestão; ela está tocando, não foi entregue sem tocar
        self._remember(track)
        self.prepare_suggestion()

    def rebuild_taste(self: Any, tracks: Iterable[Any]) -> None:
        """Depois de um reinício: a memória refeita com o que a sessão guarda, da mais velha para a mais nova. As recusas se perdem."""
        self.taste, self._request_tracks = Taste(), {}
        for track in tracks:
            self._remember(track)

    def apply_group_taste(self: Any) -> None:
        """``GROUP_TASTE`` desligado: os pedidos de cada pessoa saem da memória e a próxima é escolhida de novo; o que tocou fica."""
        if not self.group_taste() and (self.taste.asked or self.asked_tracks):
            self.taste, self._request_tracks = replace(self.taste, asked=()), {}
            self.renew_suggestion()

    def forget_person(self: Any, user_id: int) -> bool:
        """O apagamento de dados da pessoa: o que ela pediu deixa de contar, também na retomada (a marca vai com a faixa na sessão).
        Verdadeiro se algo dela estava neste player (a sessão gravada precisa da marca já)."""
        touched = False
        for track in (
            self.current,
            self.last_track,
            *self.played,
            *self.queue,
            *self.queue_autoplay,
            *self.failed_tracks,
        ):
            if track is not None and track.requester == user_id:
                track.info.setdefault("extra", {})[FORGOTTEN] = True
                touched = True
        if user_id in self._suggested_for or any(entry.user_id == user_id for entry in self.taste.asked):
            self.taste = forget_person(self.taste, user_id)
            self._keep_asked()
            self.renew_suggestion()
            touched = True
        return touched

    def forget_taste(self: Any) -> None:
        self.drop_suggestion()
        self.taste, self._request_tracks = Taste(), {}

    # ------------------------------------------------------------------ recusas

    def refuse_current(self: Any) -> None:
        """A call não quis a música de agora: só conta na primeira metade dela."""
        track = self.current
        if track is None or not 0 <= self.position * 2 < track.duration:
            return
        self.taste = refuse(self.taste, title_of(track))
        self._keep_asked()
        self.drop_suggestion()

    def refuse_suggestions(self: Any, tracks: Iterable[Any]) -> None:
        """Sugestões tiradas antes de tocar: não voltam neste player, e outra é escolhida."""
        for track in tracks:
            self.taste = drop_song(self.taste, title_of(track))
        self.renew_suggestion()

    # ------------------------------------------------------------------ a próxima

    def drop_suggestion(self: Any) -> None:
        """Joga fora a próxima e a escolha em curso."""
        self.queue_autoplay.clear()
        self._suggested_for = frozenset()
        self._handed_over = None
        task, self._suggestion_task = self._suggestion_task, None
        if task is not None and not task.done():
            task.cancel()

    def renew_suggestion(self: Any) -> None:
        self.drop_suggestion()
        self.prepare_suggestion()

    def group_changed(self: Any) -> None:
        """Alguém entrou ou saiu: se mudou quem pediu e está na call, a próxima é outra."""
        if (self.queue_autoplay or self._suggestion_task) and self._group() != self._suggested_for:
            self.renew_suggestion()

    def _group(self: Any) -> frozenset[int]:
        return group_of(self.taste, self.people_here())

    def _may_suggest(self: Any) -> bool:
        """O autoplay é quem escolhe a próxima: fila vazia, sem repetição e sem rádio, estação ou fechamento no meio."""
        return bool(
            (self.autoplay or self.keep_connected)
            and not self.queue
            and not self.queue_autoplay
            and not self.loop
            and not self.is_closing
            and getattr(self, "radio_id", None) is None
            and self.radio_mode is None
            and self.station is None
        )

    def prepare_suggestion(self: Any) -> None:
        """Escolhe a próxima em segundo plano, enquanto uma música toca, se ainda não há uma."""
        track = self.current
        if self._suggestion_task is not None or track is None or not self._may_suggest():
            return
        if track.info.get("extra", {}).get("track_loops"):
            return
        self._suggested_for = self._group()
        self._suggestion_task = asyncio.get_running_loop().create_task(self._suggest(track))

    async def _suggest(self: Any, now: Any) -> Exception | None:
        """Põe a próxima em ``queue_autoplay``. ``drop_suggestion`` cancela a tarefa, então uma escolha velha nunca chega aqui."""
        try:
            track, error = await choose_song(self, now, self.taste_rng)
        except Exception as problem:  # noqa: BLE001 - quem espera a próxima recebe a falha; só o tipo vai ao log
            logger.warning("Autoplay: a próxima música não foi escolhida (%s)", type(problem).__name__)
            track, error = None, problem
        self._suggestion_task = None
        if track is not None and (self.current or self.last_track) is now and self._may_suggest():
            self.queue_autoplay.append(track)
            self.update = True
        return error

    async def next_suggestion(self: Any) -> Choice:
        """A próxima música, agora: a que já está pronta, a que está sendo escolhida ou uma nova. Vazia se um pedido chegou no meio."""
        if self._handed_over is not None:
            self.taste = drop_song(
                self.taste, title_of(self._handed_over)
            )  # foi entregue e não tocou (sem áudio): não é sorteada de novo
        self._handed_over = None
        if (task := self._suggestion_task) is not None:
            await asyncio.wait({task})
            if not self.queue_autoplay and (self.queue or not task.cancelled()):
                return Choice(None, None if task.cancelled() else task.result())
        if self.queue_autoplay:
            choice = Choice(self.queue_autoplay.popleft())
        else:
            choice = await choose_song(self, self.current or self.last_track, self.taste_rng)
        self._handed_over = choice.track
        return choice
