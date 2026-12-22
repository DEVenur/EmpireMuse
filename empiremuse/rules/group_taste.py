"""O gosto da call: de quais músicas parte uma recomendação, quanto vale cada candidata e qual toca. Regra pura.

Quem ouve é a **call**, nunca uma pessoa: cada um que pediu pesa o mesmo, tenha pedido uma música ou vinte, e quem pediu só serve para dividir
esse peso. As listas de músicas parecidas (``Similar``), quem está na call e o gerador do sorteio chegam de fora. ``Taste`` é a memória do player:
cada função devolve uma nova, e ela nunca vai ao banco, ao log nem à API.
"""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from empiremuse.rules.radio_shuffle import ARTIST_WINDOW, TRACK_WINDOW, Track, track_key, weighted
from empiremuse.rules.song_names import SongKey, artist_key, recording_marks, song_key

ASKED_MAX = 30
RECENT_MAX = TRACK_WINDOW
GROUP_MAX = 4  # as pessoas que pediram por último
GROUP_WEIGHT = 3.0  # do grupo inteiro, em partes iguais
NOW_ASKED_WEIGHT, NOW_CHOSEN_WEIGHT = 2.0, 1.0  # a música de agora: pedida por alguém, ou escolhida pelo bot
POPULAR, UNPOPULAR = 1.5, 0.5  # o fator da mais e da menos tocada de uma lista
# O menos tocado de cada lista sai: um quarto no Last.fm; metade no Deezer, que traz também músicas desconhecidas de artistas conhecidos.
LASTFM, DEEZER = "last.fm", "deezer"  # de onde veio uma lista
LASTFM_UNHEARD, DEEZER_UNHEARD = 1 / 4, 1 / 2
FARTHEST = 0.5  # o quanto é parecida a última de uma lista que só tem a ordem
COMMON_SHARE = 1 / 3  # a parte de uma lista que faz de uma gravação (ao vivo) o normal dela
NEVER_COMMON = frozenset({"karaoke"})
REFUSED_FOR = 10  # músicas até a recusa parar de pesar
REFUSED_LAST = 2  # as recusas que puxam para baixo o que é parecido com elas
REFUSED_WEIGHT = 2.0
ARTIST_OUT_AT = 2  # recusas que tiram o artista até o fim do player
BEST = 10  # o sorteio é entre as melhores


class Windows(NamedTuple):
    """Quantas das últimas músicas, e de quantas delas o artista, não podem voltar."""

    songs: int
    artists: int


WINDOWS = (Windows(TRACK_WINDOW, ARTIST_WINDOW), Windows(25, 2), Windows(12, 1))  # as da vez e as do aperto, em ordem


class Similar(NamedTuple):
    """Uma música parecida com outra. ``match`` e ``plays`` só se comparam dentro da mesma lista."""

    song: Track
    match: float
    plays: int


class SimilarList(NamedTuple):
    """As parecidas com uma música. ``unheard``: a parte dela, a menos tocada, que só entra quando falta música."""

    songs: Sequence[Similar]
    unheard: float = LASTFM_UNHEARD
    provider: str = LASTFM


class Asked(NamedTuple):
    song: Track
    user_id: int


class Refusal(NamedTuple):
    song: Track
    songs_since: int = 0


class Seed(NamedTuple):
    song: Track
    weight: float


class Scored(NamedTuple):
    song: Track
    score: float


@dataclass(frozen=True)
class Taste:
    asked: tuple[Asked, ...] = ()  # pedidas por pessoas e que começaram a tocar, a mais nova no fim
    recent: tuple[Track, ...] = ()  # as que tocaram, pedidas ou não
    refused: tuple[Refusal, ...] = ()  # só as que ainda pesam (``REFUSED_FOR``)
    refusals: Mapping[str, int] = field(default_factory=dict)  # quantas vezes cada artista foi recusado neste player
    gone: frozenset[SongKey] = frozenset()  # não voltam neste player


# ---------------------------------------------------------------------- memória


def song_played(taste: Taste, song: Track, asked_by: int | None) -> Taste:
    """Uma música começou. ``asked_by``: quem pediu; ``None`` = o bot escolheu, e ela nunca conta como gosto do grupo."""
    asked = taste.asked if asked_by is None else (*taste.asked, Asked(song, asked_by))[-ASKED_MAX:]
    return replace(
        taste,
        asked=asked,
        recent=(*taste.recent, song)[-RECENT_MAX:],
        refused=tuple(
            entry._replace(songs_since=entry.songs_since + 1)
            for entry in taste.refused
            if entry.songs_since + 1 < REFUSED_FOR
        ),
    )


def refuse(taste: Taste, song: Track) -> Taste:
    """A call não quis esta música: ela não volta, deixa de ser ponto de partida e pesa contra o artista e o que é parecido."""
    key = song_key(song)
    artist = key[0]
    return replace(
        taste,
        asked=tuple(entry for entry in taste.asked if song_key(entry.song) != key),
        refused=(*taste.refused, Refusal(song)),
        refusals={**taste.refusals, artist: taste.refusals.get(artist, 0) + 1},
        gone=taste.gone | {key},
    )


def drop_song(taste: Taste, song: Track) -> Taste:
    """A sugestão foi tirada antes de tocar: ela não volta, e nada se conclui sobre o artista."""
    return replace(taste, gone=taste.gone | {song_key(song)})


def forget_person(taste: Taste, user_id: int) -> Taste:
    return replace(taste, asked=tuple(entry for entry in taste.asked if entry.user_id != user_id))


def forgive_artists(taste: Taste) -> Taste:
    """O último recurso do autoplay: os artistas recusados voltam a valer. As músicas recusadas (``gone``), não."""
    return replace(taste, refused=(), refusals={})


def disliked(taste: Taste) -> list[Track]:
    """As recusas que ainda puxam para baixo o que é parecido com elas."""
    return [entry.song for entry in taste.refused[-REFUSED_LAST:]]


# ---------------------------------------------------------------------- pontos de partida


def group_of(taste: Taste, here: Collection[int] | None) -> frozenset[int]:
    """Quem pediu e ainda está na call; se não sobrou ninguém (ou não dá para saber, ``None``), todos que pediram."""
    people = frozenset(entry.user_id for entry in taste.asked)
    return people if here is None else people & frozenset(here) or people


def requests(taste: Taste, here: Collection[int] | None) -> list[Track]:
    """A música mais nova de cada pessoa do grupo, de quem pediu por último para quem pediu antes."""
    group = group_of(taste, here)
    newest: dict[int, Track] = {}
    for entry in reversed(taste.asked):
        if entry.user_id in group:
            newest.setdefault(entry.user_id, entry.song)
    return list(newest.values())


def seeds(now: Track | None, taste: Taste, here: Collection[int] | None) -> list[Seed]:
    """De onde parte a recomendação: a música de agora e a mais nova de cada pessoa do grupo. Quem pediu a de agora já
    pesa por ela, e uma mais velha dessa pessoa não entra no lugar."""
    now_key = None if now is None else song_key(now)
    found: list[Seed] = []
    if now is not None:
        asked = any(song_key(entry.song) == now_key for entry in taste.asked)
        if asked or now_key not in taste.gone:
            found.append(Seed(now, NOW_ASKED_WEIGHT if asked else NOW_CHOSEN_WEIGHT))
    songs = [song for song in requests(taste, here) if song_key(song) != now_key][:GROUP_MAX]
    return [*found, *(Seed(song, GROUP_WEIGHT / len(songs)) for song in songs)]


# ---------------------------------------------------------------------- nota


def by_place(songs: Sequence[tuple[Track, int]]) -> list[Similar]:
    """As ``(música, reproduções)`` de uma fonte que só diz a ordem: a primeira é a mais parecida, e a última, a metade dela."""
    step = (1 - FARTHEST) / max(1, len(songs) - 1)
    return [Similar(song, 1 - step * place, plays) for place, (song, plays) in enumerate(songs)]


def usual_marks(songs: Collection[Track]) -> set[str]:
    """As gravações que são o normal de uma lista: no sertanejo, o sucesso É a versão ao vivo."""
    found = Counter(mark for song in songs for mark in recording_marks(song))
    return {mark for mark, times in found.items() if times >= len(songs) * COMMON_SHARE} - NEVER_COMMON


def _closeness(similar: Iterable[Similar]) -> dict[SongKey, float]:
    """O quanto cada música é parecida, de 0 a 1 dentro da lista."""
    rows = list(similar)
    top = max((row.match for row in rows), default=0.0)
    found: dict[SongKey, float] = {}
    for row in rows:
        found.setdefault(song_key(row.song), row.match / top if top > 0 else 0.0)
    return found


def _popularity(similar: Sequence[Similar], unheard: float) -> dict[SongKey, float]:
    """O fator de cada música pelo lugar dela nesta lista, sem a parte menos tocada: no mundo, uma música brasileira perderia sempre."""
    places = sorted(similar, key=lambda row: -row.plays)
    kept = places[: len(places) - int(len(places) * unheard)]
    step = (POPULAR - UNPOPULAR) / max(1, len(kept) - 1)
    place: dict[int, int] = {}  # quem empata em reproduções fica no mesmo lugar
    found: dict[SongKey, float] = {}
    for index, row in enumerate(kept):
        found.setdefault(song_key(row.song), POPULAR - step * place.setdefault(row.plays, index))
    return found


def ranked(
    sources: Sequence[Seed],
    similar: Mapping[SongKey, SimilarList],
    against: Iterable[SimilarList] = (),
    *,
    unheard: bool = False,
) -> list[Scored]:
    """As candidatas da maior para a menor nota: a soma, por ponto de partida, de peso x parecida x popularidade, menos o que é parecido com as
    recusas (``against``). ``similar``: a lista de cada ponto de partida, por ``song_key``. A que é ao vivo, cover ou karaokê só entra pela lista
    de uma que também é, ou em que isso é o normal. ``unheard``: com as menos tocadas de cada lista."""
    scores: dict[SongKey, float] = {}
    songs: dict[SongKey, Track] = {}
    for seed in sources:
        rows, cut, _ = similar.get(song_key(seed.song), SimilarList(()))
        close, popular = _closeness(rows), _popularity(rows, 0 if unheard else cut)
        allowed = recording_marks(seed.song) | usual_marks([row.song for row in rows])
        for row in rows:
            key = song_key(row.song)
            if key not in popular or recording_marks(row.song) - allowed:
                continue
            songs.setdefault(key, row.song)
            scores[key] = scores.get(key, 0.0) + seed.weight * close[key] * popular.pop(key)
    for refused in against:
        for key, close_to in _closeness(refused.songs).items():
            if key in scores:
                scores[key] -= REFUSED_WEIGHT * close_to
    found = [Scored(songs[key], score) for key, score in scores.items() if score > 0]
    return sorted(found, key=lambda scored: -scored.score)


# ---------------------------------------------------------------------- escolha


def open_songs(
    songs: Iterable[Track], taste: Taste, out: Collection[SongKey], windows: Windows | None = WINDOWS[0]
) -> list[Track]:
    """As que podem tocar agora, na mesma ordem. Nunca abrem: as recusas e ``out`` (a de agora, a fila). Fora disso, valem as janelas; sem elas
    (``None``, o último recurso), vem primeiro a que nunca tocou, e antes a do artista que tocou há mais tempo, para não girar entre duas músicas. Uma
    candidata sem artista (as recomendações do SoundCloud) é comparada só pelo título."""
    closed = {*taste.gone, *out}
    closed |= {("", title) for _, title in closed}
    barred = {artist_key(entry.song.artist) for entry in taste.refused}
    barred |= {artist for artist, times in taste.refusals.items() if times >= ARTIST_OUT_AT}
    left = [song for song in songs if (key := song_key(song)) not in closed and (not key[0] or key[0] not in barred)]
    if windows is None:
        songs_at = {song_key(song): place for place, song in enumerate(taste.recent)}
        songs_at.update({("", song_key(song)[1]): place for place, song in enumerate(taste.recent)})
        artists_at = {artist_key(song.artist): place for place, song in enumerate(taste.recent)}
        return sorted(
            left, key=lambda song: (songs_at.get(song_key(song), -1), artists_at.get(artist_key(song.artist), -1))
        )
    played = {song_key(song) for song in taste.recent[-windows.songs :]}
    played |= {("", title) for _, title in played}
    near = {artist_key(song.artist) for song in taste.recent[-windows.artists :]} - {""}
    return [song for song in left if song_key(song) not in played and artist_key(song.artist) not in near]


def pick(
    found: Sequence[Scored],
    taste: Taste,
    out: Collection[SongKey],
    rng: random.Random,
    windows: Windows = WINDOWS[0],
) -> Track | None:
    """A próxima música: sorteada, pelo peso da nota, entre as melhores que podem tocar agora."""
    best = open_songs([scored.song for scored in found], taste, out, windows)[:BEST]
    if not best:
        return None
    return weighted(best, rng, {track_key(scored.song): scored.score for scored in found})
