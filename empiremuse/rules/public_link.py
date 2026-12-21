"""O link de uma faixa que pode ser contada ou dita a um serviço de fora: de um site conhecido e que não é secreto. Regra pura."""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import unquote

from empiremuse.rules.node_links import SOUNDCLOUD
from empiremuse.rules.player_links import DESTINATION_MAX, PlayerLink, read_track_link

_SECRET_PATH = re.compile(r"/s-[a-z0-9]")


def public_link(raw: object) -> Optional[PlayerLink]:
    """O link da faixa, ou ``None`` para o áudio direto, a rádio, o arquivo e o link secreto do SoundCloud.

    O vídeo não listado do YouTube não se reconhece pelo link.
    """
    link = read_track_link(raw, DESTINATION_MAX)
    if link is None or not isinstance(raw, str):
        return None
    text = unquote(raw).lower()
    if link.source == SOUNDCLOUD and (
        "secret_token" in text or _SECRET_PATH.search(text.partition("soundcloud.com/")[2])
    ):
        return None
    return link
