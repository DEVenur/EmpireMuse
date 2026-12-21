"""Os links que "adicionar por URL" do player aceita: faixa, álbum e playlist de sites conhecidos. Regra pura.

O link passa pelo mesmo leitor do resto do bot (``split_link``: ``https``, host por igualdade, sem porta nem usuário) e nada dele é
repassado: ``PlayerLink.url`` é montado do site e dos ids. Perfil, canal, página de busca e arquivo solto não são links do player. O
``/play`` continua aceitando o que aceita.
"""

from __future__ import annotations

import re
from typing import NamedTuple, Optional
from urllib.parse import SplitResult, parse_qsl, urlsplit

from empiremuse.rules.node_links import (
    DEEZER,
    DEEZER_HOSTS,
    SOUNDCLOUD,
    SOUNDCLOUD_HOSTS,
    SOURCE_HOSTS,
    SPOTIFY,
    YOUTUBE,
    YOUTUBE_HOSTS,
    read_node_link,
    youtube_video_url,
)
from empiremuse.rules.spotify_links import ALBUM, PLAYLIST, SHORT_HOST, TRACK, parse_link
from empiremuse.rules.urls import split_link

URL_MAX = 250  # do que a pessoa digita
DESTINATION_MAX = 2048  # do destino de um atalho, que vem com os parâmetros de rastreio do site
TIDAL, APPLE, BANDCAMP = "tidal", "applemusic", "bandcamp"
BANDCAMP_SUFFIX = ".bandcamp.com"  # com o ponto: cada artista tem o próprio subdomínio
SHORT_HOSTS = frozenset({SHORT_HOST, "on.soundcloud.com", "deezer.page.link"})
APPLE_HOSTS = frozenset({"music.apple.com"})

_HTTPS = ("https",)
_MIX = "RD"  # a lista que o YouTube monta na hora em volta de um vídeo: não é uma playlist
_SOUNDCLOUD_TRACK = re.compile(r"/([A-Za-z0-9_-]{1,128})/([A-Za-z0-9_-]{1,128})/?")
_SOUNDCLOUD_PAGES = frozenset(
    "search discover you charts stream feed upload settings messages notifications pages tags people stations library".split()
)
_SOUNDCLOUD_TABS = frozenset(
    "tracks popular-tracks albums sets playlists reposts likes comments followers following spotlight toptracks".split()
)
_DEEZER = re.compile(r"/(?:[A-Za-z]{2}/)?(track|album|playlist)/([0-9]{1,20})/?")
_TIDAL = re.compile(r"/(?:browse/)?(?:album/[0-9]{1,20}/)?(track|album)/([0-9]{1,20})(?:/u)?/?")
_TIDAL_LIST = re.compile(r"/(?:browse/)?(playlist)/([0-9a-fA-F-]{36})/?")
_APPLE = re.compile(r"/([A-Za-z]{2}/)?(album|playlist|song)/(?:[^/]+/)?([A-Za-z0-9.-]{1,64})/?")
_APPLE_TRACK = re.compile(r"[0-9]{1,20}")
_BANDCAMP = re.compile(r"/(track|album)/([A-Za-z0-9_-]{1,200})/?")


class PlayerLink(NamedTuple):
    source: str  # o site, com o nome que o nó de áudio dá a ele
    url: str
    playlist_url: str = ""  # só no vídeo aberto dentro de uma playlist: a pessoa escolhe um dos dois


def _youtube(parts: SplitResult) -> Optional[PlayerLink]:
    link = read_node_link(parts.geturl())
    if link is not None and not link.video:
        return None if link.playlist.startswith(_MIX) else PlayerLink(YOUTUBE, link.url)
    if not (url := youtube_video_url(parts)):
        return None
    whole = link.playlist_url if link is not None and not link.playlist.startswith(_MIX) else ""
    return PlayerLink(YOUTUBE, url, whole)


def _soundcloud(parts: SplitResult) -> Optional[PlayerLink]:
    if (link := read_node_link(parts.geturl())) is not None:
        return PlayerLink(SOUNDCLOUD, link.url)
    found = _SOUNDCLOUD_TRACK.fullmatch(parts.path)
    if found is None or found[1].lower() in _SOUNDCLOUD_PAGES or found[2].lower() in _SOUNDCLOUD_TABS:
        return None
    return PlayerLink(SOUNDCLOUD, f"https://soundcloud.com/{found[1]}/{found[2]}")


def _deezer(parts: SplitResult) -> Optional[PlayerLink]:
    found = _DEEZER.fullmatch(parts.path)
    return PlayerLink(DEEZER, f"https://www.deezer.com/{found[1]}/{found[2]}") if found else None


def _tidal(parts: SplitResult) -> Optional[PlayerLink]:
    found = _TIDAL.fullmatch(parts.path) or _TIDAL_LIST.fullmatch(parts.path)
    return PlayerLink(TIDAL, f"https://tidal.com/{found[1]}/{found[2]}") if found else None


def _apple(parts: SplitResult) -> Optional[PlayerLink]:
    found = _APPLE.fullmatch(parts.path)
    if found is None:
        return None
    url = f"https://music.apple.com/{found[1] or ''}{found[2]}/{found[3]}"
    tracks = [value for name, value in parse_qsl(parts.query) if name == "i"]
    if found[2] == ALBUM and len(tracks) == 1 and _APPLE_TRACK.fullmatch(tracks[0]):
        url = f"{url}?i={tracks[0]}"
    return PlayerLink(APPLE, url)


def _bandcamp(parts: SplitResult) -> Optional[PlayerLink]:
    found = _BANDCAMP.fullmatch(parts.path)
    return PlayerLink(BANDCAMP, f"https://{parts.netloc.lower()}/{found[1]}/{found[2]}") if found else None


_READERS = (
    (YOUTUBE_HOSTS, (), _youtube),
    (SOUNDCLOUD_HOSTS, (), _soundcloud),
    (DEEZER_HOSTS, (), _deezer),
    (SOURCE_HOSTS[TIDAL], (), _tidal),
    (APPLE_HOSTS, (), _apple),
    (frozenset[str](), (BANDCAMP_SUFFIX,), _bandcamp),
)


def _whole(raw: object, limit: int = URL_MAX) -> Optional[str]:
    """O texto só com o link: sem outra palavra junto e até ``limit`` caracteres."""
    if not isinstance(raw, str) or len(text := raw.strip()) > limit or len(text.split()) != 1:
        return None
    return text


def read_player_link(raw: object, limit: int = URL_MAX) -> Optional[PlayerLink]:
    """A faixa, o álbum ou a playlist do link, ou ``None`` para todo o resto (inclusive o link curto)."""
    if (text := _whole(raw, limit)) is None:
        return None
    if (link := parse_link(text)) is not None:
        return PlayerLink(SPOTIFY, link.url) if link.kind in (TRACK, ALBUM, PLAYLIST) else None
    for hosts, suffixes, read in _READERS:
        if parts := split_link(text, _HTTPS, hosts, suffixes):
            return read(parts)
    return None


def _is_track(link: PlayerLink) -> bool:
    kind, *rest = urlsplit(link.url).path.strip("/").split("/")
    if link.source == YOUTUBE:
        return kind == "watch"
    if link.source == SOUNDCLOUD:
        return len(rest) == 1  # ``/pessoa/faixa``; a lista é ``/pessoa/sets/nome``
    if link.source == APPLE:
        return "?i=" in link.url or "song" in (kind, *rest[:1])
    return kind == TRACK


def read_track_link(raw: object, limit: int = URL_MAX) -> Optional[PlayerLink]:
    """O link de uma faixa só, sem a playlist por onde ela foi aberta; ``None`` para o de álbum, o de playlist e todo o resto."""
    link = read_player_link(raw, limit)
    if link is None or not _is_track(link) or len(link.url) > URL_MAX:
        return None
    return PlayerLink(link.source, link.url)


def short_player_link(raw: object) -> Optional[str]:
    """O link curto pronto para o único pedido que diz para onde ele aponta; o destino passa por ``read_player_link``."""
    if (text := _whole(raw)) is None or (parts := split_link(text, _HTTPS, SHORT_HOSTS)) is None:
        return None
    if not parts.path.strip("/"):
        return None
    return f"https://{parts.netloc.lower()}{parts.path}" + (f"?{parts.query}" if parts.query else "")
