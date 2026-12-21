# -*- coding: utf-8 -*-
from __future__ import annotations

from empiremuse.utils.music.models.tracks import PartialTrack
from empiremuse.utils.music.models.helpers import logger
from empiremuse.utils.music.models.autoqueue_steps import (
    _aq_report_failure,
    _rt_apply_selected_track,
    _rt_cache_selected_result,
    _rt_cache_key,
    _rt_cached_result,
    _rt_last_resort,
    _rt_pick_candidate,
    _rt_query_results,
    _rt_report_failure,
    _rt_search_queries,
    _RT_QUERY_FAILED,
    _RT_RESTARTED,
)
from empiremuse.utils.music.models.step_state import ResolveTrackState


RESOLVE_ERROR = "resolve_error"  # em ``info["extra"]``: a busca falhou (nó, limite, rede), não "nenhum resultado"


def resolve_error(track) -> bool:
    """A última ``resolve_track`` desta faixa terminou sem id por FALHA da busca, não por falta de resultado."""
    return bool((getattr(track, "info", None) or {}).get("extra", {}).get(RESOLVE_ERROR))


def _mark_resolve_error(track) -> None:
    track.info.setdefault("extra", {})[RESOLVE_ERROR] = True


class PlayerAutoqueueMixin:
    async def get_autoqueue_tracks(self):
        """A próxima música do autoplay, ou ``None`` (e o aviso no canal) se nem a reserva achou uma."""
        if getattr(self, "radio_id", None) is not None:
            return None  # rádio nunca toca por sugestão: só o que o runner mandou (nem por outro caminho que chame o autoplay)
        if self.queue_autoplay:  # pronta: não há o que esperar
            return (await self.next_suggestion()).track
        if self.locked:
            return None
        self.locked = True
        try:
            choice = await self.next_suggestion()
        finally:
            self.locked = False
        if choice.track is None and not self.queue:
            await _aq_report_failure(self, choice.error)
        return choice.track

    async def resolve_track(self, track: PartialTrack, force=False):
        if track.id:
            return
        track.info.get("extra", {}).pop(RESOLVE_ERROR, None)  # vale só a tentativa de agora

        req = ResolveTrackState(check_duration=bool(track.duration))

        try:
            search = _rt_search_queries(self, track, force)

            if search is None:
                return

            search_queries, direct = search
            req.cache_key = _rt_cache_key(track, direct)
            req.cached = _rt_cached_result(self, req)

            for query in search_queries:
                result = await _rt_query_results(self, track, query, req)

                if result is _RT_RESTARTED:
                    return

                if result is _RT_QUERY_FAILED:
                    continue

                req.selected_track = _rt_pick_candidate(track, result, req)

                if req.selected_track:
                    req.selected_result = result
                    break

            if not req.selected_track:
                req.selected_track = _rt_last_resort(track, req.tracks, self.bot.user.id)
                if not req.selected_track:
                    # sem consulta nenhuma (o nó não tem provedor de busca) também é falha da BUSCA: não prova que a faixa não existe
                    if req.exceptions or not search_queries:
                        _mark_resolve_error(track)
                        reason = (
                            ", ".join(type(e).__name__ for e in req.exceptions)
                            if req.exceptions
                            else "nenhum provedor de busca no nó"
                        )
                        logger.warning("Falha ao resolver PartialTrack (%s)", reason)
                        logger.debug("Exceções ao resolver PartialTrack: %r", req.exceptions)
                    return

            _rt_cache_selected_result(self, track, req)
            track.info.setdefault("extra", {})["resolved_by_search"] = not direct
            _rt_apply_selected_track(track, req.selected_track)

        except Exception as e:
            _mark_resolve_error(track)
            await _rt_report_failure(self, track, e)
