# -*- coding: utf-8 -*-
from __future__ import annotations

import datetime
import logging
import re
from typing import TYPE_CHECKING

import disnake
from yt_dlp import YoutubeDL

import empiremuse.wavelink as wavelink
from empiremuse.rules.error_code import safe_error_code
from empiremuse.rules.text import plain_snippet

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore


exclude_tags = ["remix", "edit", "extend", "compilation", "mashup", "mixed"]
exclude_tags_2 = ["extend", "compilation", "mashup", "nightcore", "8d", "mixed"]

# Similaridade mínima (token_set_ratio, 0-100) entre o título da candidata e o da faixa original.
TITLE_MATCH_THRESHOLD = 75

emoji_pattern = re.compile(r"<a?:.+?:\d+?>")

# O logger leva o nome do pacote (e não o de helpers.py), como quando tudo morava em models.py.
logger = logging.getLogger(__package__)

# A mensagem do Lavalink (por exemplo, "This video is unavailable") pode ser mostrada a quem usa o bot; a causa e a pilha não.
LAVALINK_MESSAGE_LIMIT = 200
LAVALINK_LOG_LIMIT = 1000


def lavalink_text(message) -> str:
    """Mensagem de falha do Lavalink para mostrar: uma linha, truncada e dentro de um code span.

    O nó pode ser de terceiros: no code span a URL solta não vira link e ``<@id>``/``<#id>``/``@everyone`` não são
    renderizados. ``plain_snippet`` já troca a crase por apóstrofo, então o texto não fecha o span. Vazio não gera span.
    """
    text = plain_snippet(message, LAVALINK_MESSAGE_LIMIT)
    return f"`{text}`" if text else ""


def log_autoplay_failure(error: BaseException, *, node: str, severity: str | None = None) -> str:
    """Registra por que o autoplay não achou música e devolve o código da falha. Só o tipo: a mensagem do erro traz o endereço da busca, com o que
    a call ouve. O nó que não carregou uma busca é WARNING; qualquer outra falha é ERROR."""
    code = safe_error_code()
    logger.log(
        logging.WARNING if isinstance(error, wavelink.TrackLoadError) else logging.ERROR,
        "Falha ao obter dados do autoplay%s: %s, servidor=%s, severidade=%s",
        f" [{code}]" if code else "",
        type(error).__name__,
        node,
        severity,
        # O agregador usa o código para apontar o que já foi impresso (K8/K15).
        extra={"error_code": code} if code else None,
    )
    return code


thread_archive_time = {
    60: 30,
    24: 720,
    2880: 720,
    10080: 2880,
}

providers_dict = {
    "youtube": "ytmsearch",
    "soundcloud": "scsearch",
    "applemusic": "amsearch",
    "deezer": "dzsearch",
    "spotify": "spsearch",
    "tidal": "tdsearch",
}

native_sources = {
    "http",
    "youtube",
    "soundcloud",
    "tts",
    "reddit",
    "ocremix",
    "tiktok",
    "mixcloud",
    "soundgasm",
    "flowerytts",
    "vimeo",
    "twitch",
    "bandcamp",
    "local",
}


def get_start_pos(player, track, extra_milliseconds=0):
    if not track.is_stream:
        difference = (
            (disnake.utils.utcnow() + datetime.timedelta(milliseconds=int(extra_milliseconds))).timestamp() * 1000
        ) - player.last_update
        position = player.last_position + difference
        if 0 < position < track.duration:
            return min(position, track.duration)
    return 0


class CustomYTDL(YoutubeDL):
    def save_cookies(self):
        pass


class SilentYTDLLogger:
    """O yt-dlp escreve o erro na saída de erros mesmo com ``quiet``, e ele traz o id do canal ou da playlist."""

    def debug(self, _message: str) -> None: ...

    info = warning = error = debug


def music_mode(bot: BotCore):
    return wavelink.Client(bot=bot)


async def rejoin(player, channel_id: int) -> None:
    """A volta à call por conta do próprio player: a falha vai ao log e quem chama segue (``connect`` a levanta para quem pediu a
    entrada)."""
    try:
        await player.connect(channel_id)
    except Exception:
        logger.exception("Falha em voltar à call")
