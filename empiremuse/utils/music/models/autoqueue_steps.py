# -*- coding: utf-8 -*-
"""O aviso do autoplay que não achou música e as etapas de `LavalinkPlayer.resolve_track` (o áudio de uma faixa que só tem nome)."""

from __future__ import annotations

import asyncio

import disnake

import empiremuse.wavelink as wavelink
from empiremuse.rules.isrc import valid_isrc
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import other_recording
from empiremuse.utils.music.converters import md_code
from empiremuse.utils.music.errors import (
    code_suffix,
    log_unexpected_error,
)
from empiremuse.utils.music.models.tracks import LavalinkPlaylist, LavalinkTrack
from empiremuse.utils.music.models.helpers import (
    exclude_tags,
    lavalink_text,
    log_lavalink_failure,
    logger,
    native_sources,
)


async def _aq_report_failure(self, exception):
    """Avisa no canal que o autoplay não encontrou músicas."""
    if exception:
        if isinstance(exception, wavelink.TrackLoadError):
            error_code = log_lavalink_failure(
                "Falha ao obter dados do autoplay",
                message=exception.message,
                cause=exception.cause,
                severity=exception.severity,
                node=self.node.identifier,
            )
            error_msg = (
                f"**Mensagem:** {lavalink_text(exception.message)}\n"
                f"**Nível:** {md_code(exception.severity)}\n"
                f"**Servidor de música:** {md_code(self.node.identifier)}{code_suffix(error_code, self.tr)}"
            )
        else:
            error_code = log_unexpected_error(logger, exception, "autoplay")
            error_msg = f"**Ocorreu um erro inesperado.**{code_suffix(error_code, self.tr)}"
    else:
        error_msg = "Não houve resultados relacionados as músicas tocadas..."

    try:
        embed = disnake.Embed(
            description=f"**Falha ao obter dados do autoplay:**\n{error_msg}", color=disnake.Colour.red()
        )
        await self.text_channel.send(embed=embed, delete_after=10)
    except Exception:
        logger.exception("Falha em _aq_report_failure")
    await asyncio.sleep(7)


# Sentinelas de `_rt_query_results` (um resultado vazio ou `None` da busca é um resultado válido).
_RT_RESTARTED = object()
_RT_QUERY_FAILED = object()


def _rt_cache_key(track, direct):
    """Tudo o que a busca usa: o link, quando é ele que vai ao nó (``direct``); senão os textos e o ISRC de ``_rt_provider_queries``."""
    source = track.info["sourceName"]
    if direct:
        return ("link", source, track.uri)
    return ("text", source, tuple(track.authors), track.single_title, valid_isrc(track.info.get("isrc")))


def _rt_provider_queries(self, track):
    search_queries = []
    for sp in self.node.partial_providers:
        if track.info["sourceName"] == "youtube" and sp.startswith(("ytsearch:", "ytmsearch:")) and not self.native_yt:
            continue

        if "{isrc}" in sp:
            if isrc := valid_isrc(track.info.get("isrc")):
                search_queries.append(sp.replace("{isrc}", isrc))
            continue
        search_queries.append(sp.replace("{title}", track.single_title).replace("{author}", ", ".join(track.authors)))
    return search_queries


def _rt_search_queries(self, track, force):
    """Consultas e se usam o link direto; `None` quando a faixa não deve ser resolvida agora."""

    direct = False
    if track.info["sourceName"] == "http":
        search_queries = [track.uri or track.search_uri]
        direct = True
    elif (
        track.info["sourceName"] == "youtube"
        and not force
        and (not self.native_yt or not self.node.prefer_youtube_native_playback)
    ):
        return None
    else:
        search_queries = []

    if not search_queries:
        if (
            not force
            and track.info["sourceName"] in self.node.info.get("sourceManagers", [])
            and (not self.node.only_use_native_search_providers or track.info["sourceName"] in native_sources)
        ):
            search_queries = [track.uri]
            direct = True
        else:
            search_queries = _rt_provider_queries(self, track)

    return search_queries, direct


def _rt_drop_youtube_providers(self):
    cog = self.bot.get_cog("Music")
    cog.remove_provider(self.node.search_providers, ["ytsearch", "ytmsearch"])
    cog.remove_provider(
        self.node.partial_providers,
        [
            'ytsearch:"{isrc}"',
            'ytsearch:"{title} - {author}"',
            'ytmsearch:"{isrc}"',
            'ytmsearch:"{title} - {author}"',
        ],
    )
    self.native_yt = False


def _rt_cached_result(self, req):
    """Resultado guardado para esta faixa por outro servidor, ou `None` (vazio conta como ausente)."""

    return self.bot.pool.partial_track_cache.get(req.cache_key) or None


async def _rt_query_results(self, track, query, req):
    """Resultado da busca de `query` (do cache na 1ª consulta, senão do nó), `_RT_QUERY_FAILED` ou `_RT_RESTARTED`."""

    if req.cached is not None:
        result, req.cached = req.cached, None
        return result

    try:
        result = await self.node.get_tracks(
            query,
            track_cls=LavalinkTrack,
            playlist_cls=LavalinkPlaylist,
            check_title=60 if query.startswith(("ytmsearch", "ytsearch", "scsearch")) else 75,
        )
    except Exception as e:
        if track.info["sourceName"] == "youtube" and any(
            msg in str(e)
            for msg in (
                "This video is not available",
                "YouTube WebM streams are currently not supported.",
                "Video returned by YouTube isn't what was requested",
                "The video returned is not what was requested.",
            )
        ):
            _rt_drop_youtube_providers(self)
            await self.resolve_track(track)
            return _RT_RESTARTED
        req.exceptions.append(e)
        return _RT_QUERY_FAILED

    try:
        result = result.tracks
    except AttributeError:
        pass

    return result


NO_STREAM_ERROR = (
    "No playable stream"  # o que o nó diz quando o candidato escolhido não tem stream tocável (ERR-65FEA7)
)
REJECTED_CANDIDATES_MAX = 3  # candidatos sem stream que uma faixa pode trocar antes de falhar


def _rt_rejected(track) -> list:
    """Os candidatos já recusados desta parcial (ids), guardados na própria faixa."""
    return track.info.setdefault("extra", {}).setdefault("rejected", [])


def reject_no_stream(track, message) -> bool:
    """O candidato escolhido para ``track`` não tem stream ("No playable stream"): recusa-o e solta a escolha para ``resolve_track`` ir ao próximo.

    ``True`` se vale tentar de novo (até ``REJECTED_CANDIDATES_MAX`` por faixa); qualquer outro erro, ou o teto, é ``False`` e a faixa falha como antes.
    """
    rejected = _rt_rejected(track)
    if not track.id or NO_STREAM_ERROR not in str(message or "") or len(rejected) >= REJECTED_CANDIDATES_MAX:
        return False
    rejected.append(track.id)
    track.id = None
    track.info.pop("id", None)
    return True


DURATION_SLACK_MS = 10_000
LAST_RESORT_SLACK_MS = 60_000  # a versão do rádio ou a do clipe ainda é a música; uma hora dela em repetição, não


def _rt_wrong_version(track, found) -> bool:
    """`found` é ao vivo, cover, karaokê ou alterada, e o pedido não é: "Evidências (Ao Vivo)" pedida pelo nome continua valendo."""
    asked = Track(getattr(track, "author", ""), getattr(track, "single_title", track.title))
    return other_recording(asked, f"{found.title} {getattr(found, 'author', '')}")


def _rt_last_resort(track, tracks, bot_id):
    """Nenhum candidato passou. Uma pessoa pediu: o primeiro, como sempre. O bot escolheu (autoplay, estação, rádio 24 h): só a gravação certa, a
    de duração mais próxima, ou nenhuma: tocar outra coisa é pior do que passar à próxima."""
    if track.requester != bot_id:
        return tracks[0] if tracks else None
    right = [t for t in tracks if not t.is_stream and not _rt_wrong_version(track, t)]
    if track.duration:
        right = [t for t in right if abs(t.duration - track.duration) <= LAST_RESORT_SLACK_MS]
        right.sort(key=lambda t: abs(t.duration - track.duration))
    return right[0] if right else None


def _rt_pick_candidate(track, result, req):
    """Primeira faixa de `result` que serve para a parcial: sem stream, da mesma versão, sem tags excluídas, duração próxima, e que o nó já não recusou."""

    try:
        if result[0].info["sourceName"] == "bandcamp":
            req.check_duration = False
    except Exception:
        pass

    has_exclude_tags = any(tag for tag in exclude_tags if tag.lower() in track.title.lower())

    if req.first_result is None and result:
        req.first_result = result

    rejected = _rt_rejected(track)
    req.tracks.extend(t for t in result if t.id not in rejected)

    for t in result:
        if t.is_stream or t.id in rejected:
            continue

        if _rt_wrong_version(track, t):
            continue

        if not has_exclude_tags and any(tag for tag in exclude_tags if tag.lower() in t.title.lower()):
            continue

        if req.check_duration and not abs(t.duration - track.duration) < DURATION_SLACK_MS:
            continue

        return t

    return None


def _rt_cache_selected_result(self, track, req):
    """Guarda para os outros servidores só o resultado que levou à faixa escolhida (nunca o que foi rejeitado).

    Os candidatos que o nó recusou por falta de stream saem da cópia guardada: outra faixa igual não começa pelo mesmo candidato morto.
    """

    source = req.selected_result if req.selected_result is not None else req.first_result
    rejected = _rt_rejected(track)
    if rejected and source:
        source = [t for t in source if t.id not in rejected]
    self.bot.pool.partial_track_cache[req.cache_key] = source


def _rt_apply_selected_track(track, selected_track):
    track.id = selected_track.id
    track.info["id"] = selected_track.id
    track.info["length"] = selected_track.duration
    if track.info["sourceName"] == "last.fm":
        track.info["pluginInfo"] = selected_track.info.get("pluginInfo", {})
        track.info["author"] = selected_track.author
        track.info["title"] = selected_track.title
        track.info["sourceName"] = selected_track.info["sourceName"]
        track.info["uri"] = selected_track.info["uri"]
    else:
        track.info["sourceNameOrig"] = selected_track.info["sourceName"]
        if not track.info["author"]:
            track.info["author"] = selected_track.author
    if not track.duration:
        track.info["duration"] = selected_track.duration
    if not track.thumb:
        track.info["artworkUrl"] = selected_track.thumb


async def _rt_report_failure(self, track, e):
    error_code = log_unexpected_error(
        logger, e, f"obtenção de informação da PartialTrack {track.uri or track.search_uri}"
    )
    await self.report_error(e, error_code)
