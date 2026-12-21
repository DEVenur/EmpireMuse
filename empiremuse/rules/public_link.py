"""O link de uma faixa que pode ser contada a um serviço de fora: de um site conhecido e que não é secreto. Regra pura."""

from __future__ import annotations

import re
from urllib.parse import unquote

from empiremuse.rules.node_links import SOUNDCLOUD_HOSTS, SOURCE_HOSTS, WEB_SCHEMES, YOUTUBE_HOSTS
from empiremuse.rules.urls import split_link

_HOSTS = frozenset[str]().union(YOUTUBE_HOSTS, SOUNDCLOUD_HOSTS, *SOURCE_HOSTS.values())
_BANDCAMP = re.compile(r"https?://([a-z0-9-]+\.bandcamp\.com)/", re.IGNORECASE)  # cada artista tem o próprio subdomínio
_SECRET_PATH = re.compile(r"/s-[a-z0-9]")


def public_link(raw: object) -> bool:
    """Falso para áudio direto, rádio, arquivo e o link secreto do SoundCloud. O vídeo não listado do YouTube não se reconhece pelo link."""
    if not isinstance(raw, str):
        return False
    if found := _BANDCAMP.match(raw):
        return split_link(raw, WEB_SCHEMES, {found[1].lower()}) is not None
    if split_link(raw, WEB_SCHEMES, _HOSTS) is None:
        return False
    if split_link(raw, WEB_SCHEMES, SOUNDCLOUD_HOSTS) is None:
        return True
    text = unquote(raw).lower()
    return "secret_token" not in text and not _SECRET_PATH.search(text.partition("soundcloud.com/")[2])
