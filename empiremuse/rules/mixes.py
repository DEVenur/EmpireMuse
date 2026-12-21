"""Os mixes da home (contrato do player, I8b): quais gêneros entram em cada dia e em que ordem as músicas de um são sorteadas. Regra pura.

Os mixes são os mesmos para todo mundo: saem do catálogo de gêneros das rádios 24 h e da lista popular de cada um, nunca do que alguém ouviu. O
gerador tem o dia e o gênero como semente, então o mesmo dia dá a mesma ordem, também depois de um reinício.
"""

from __future__ import annotations

import random
from collections.abc import Iterator, Sequence
from datetime import date

from empiremuse.rules.radio_hits import popularity_weights
from empiremuse.rules.radio_shuffle import Track, track_key, weighted

PER_GROUP = 4  # mixes por dia de cada grupo do catálogo (internacional e brasileiro)
SONGS = 30
LEAST_SONGS = 15  # com menos, o gênero fica de fora no dia
PER_ARTIST = 2
TRIES = 60  # nomes procurados por mix


def genres_from(day: str, genres: Sequence[str]) -> list[str]:
    """Os gêneros de um grupo na ordem do dia: os ``PER_GROUP`` primeiros são os de hoje, os outros são a reserva. Cada dia começa onde o anterior
    parou, então todos aparecem antes de um repetir."""
    start = date.fromisoformat(day).toordinal() * PER_GROUP % len(genres)
    return [*genres[start:], *genres[:start]]


def drawn(day: str, genre: str, hits: Sequence[Track]) -> Iterator[Track]:
    """As músicas da lista popular (``hits``, da maior para a menor) na ordem do sorteio, cada uma uma vez, com os pesos das rádios. Sorteia só
    as que forem lidas: a lista inteira de uma vez pararia o laço do bot."""
    rng, weights, left = random.Random(f"{day}:{genre}"), popularity_weights(hits), list(hits)
    while left:
        song = weighted(left, rng, weights)
        left = [other for other in left if track_key(other) != track_key(song)]
        yield song
