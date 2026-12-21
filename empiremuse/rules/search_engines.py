"""Os motores de busca de música que o bot conhece e o prefixo de cada um no nó de áudio. Regra pura."""

from __future__ import annotations

from collections.abc import Collection, Iterable

SEARCH_PROVIDERS = {
    "youtube": "ytsearch",
    "soundcloud": "scsearch",
    "spotify": "spsearch",
    "tidal": "tdsearch",
    "bandcamp": "bcsearch",
    "applemusic": "amsearch",
    "deezer": "dzsearch",
    "jiosaavn": "jssearch",
}
LABELS = {
    "youtube": "YouTube",
    "soundcloud": "SoundCloud",
    "spotify": "Spotify",
    "tidal": "TIDAL",
    "bandcamp": "Bandcamp",
    "applemusic": "Apple Music",
    "deezer": "Deezer",
    "jiosaavn": "JioSaavn",
}


def active_engines(nodes: Iterable[Collection[str]]) -> list[str]:
    """Os motores que pelo menos um nó atende agora. ``nodes``: os prefixos ligados em cada nó."""
    prefixes = {prefix for providers in nodes for prefix in providers}
    return [engine for engine, prefix in SEARCH_PROVIDERS.items() if prefix in prefixes]
