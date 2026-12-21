"""As regras puras dos hits da rádio personalizada: que gravação de uma música entra, quem é do gênero e quanto cada música pesa no sorteio.

Uma rádio de gênero toca o que é conhecido: a popularidade decide quem entra no pool (``build_hits``) e pesa no sorteio (``popularity_weights``). Aqui só
há dados e decisões, sem rede nem relógio; a busca fica em ``utils/radio/deezer_feed.py`` (gêneros) e ``utils/radio/artist_hits.py`` (artistas).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable, Sequence
from typing import NamedTuple

from empiremuse.rules.radio_shuffle import Track, track_key

GENRE_PER_ARTIST = 6  # músicas de um artista no pool de um gênero: só as grandes
GENRE_POOL_MAX = 150  # umas 9 h de música; com a janela de 50, uma faixa não volta em umas 3 h
ARTISTS_POOL_TARGET = 100  # estação de artistas: a soma que se quer, dividida pelos artistas
ARTISTS_PER_ARTIST_MAX = 20  # com o limite de 10 artistas por estação, ficam de 10 a 20 de cada
# O peso no sorteio, da mais popular à última. Não é quantas vezes mais ela toca: as janelas (50 músicas, 4 artistas) tiram as mais sorteadas do sorteio
# seguinte, e o que se ouve é a parte de cima do pool saindo cerca do dobro da de baixo.
TOP_WEIGHT = 4.0
TAIL_WEIGHT = 1.0


class Hit(NamedTuple):
    """Uma música candidata. ``score`` só se compara dentro da mesma fonte (no Deezer, o ``rank``)."""

    artist_id: int
    artist: str
    title: str
    score: float
    duration_ms: int = 0  # 0 = a fonte não diz


_WORDS = r"(?<![^\W_])(?:{})(?![^\W_])"
_UNWANTED = re.compile(
    _WORDS.format(
        r"karaok[eê]|playback|made famous|remix(?:es|ed)?|rmx|mashup|megamix"
        r"|sped[- ]?up|speed[- ]?up|nightcore|8d|a ?capp?ella|commentary|interlude|skit"
        r"|christmas(?:time)?|x-?mas|santa (?:claus|baby|tell me|doesn.?t)|(?:oh|dear|hey),? santa|hark!? the herald|rudolph|sleigh|jingle bells?|mistletoe|snowman|let it snow|the snow is falling|noel|natal|natalina|navidad"
        r"|papai noel|noite feliz|merry|merriest|yule|yuletide|caroling|o holy night|silent night|winter wonderland|silver bells|joy to the world"
        r"|midnight clear|cold december night|baby,? it[’']?s cold outside|most wonderful time|doing new year[’']?s(?: eve)?|drummer boy|deck the halls"
    ),
    re.IGNORECASE,
)
# Palavras que também dão nome a músicas ("Mixed Nuts", "Lullaby"): só dizem a gravação entre parênteses ou depois de " - ".
_ASIDE = _WORDS.format(r"instrumental|tribute|tributo|cover|mixed|lullaby")
_UNWANTED_ASIDE = re.compile(rf"[(\[][^()\[\]]*{_ASIDE}[^()\[\]]*[)\]]|\s[-–]\s.*{_ASIDE}", re.IGNORECASE)
# O que fica de fora, a não ser no gênero em que é o próprio sucesso (``accepts`` do catálogo).
BY_GENRE = {
    "medley": re.compile(_WORDS.format(r"medley|pot[- ]?pourri"), re.IGNORECASE),
    "slowed": re.compile(_WORDS.format(r"slowed|reverb"), re.IGNORECASE),
}
_ALTERNATE = re.compile(
    _WORDS.format(
        r"live|ao vivo|en vivo|acoustic|ac[uú]stico|unplugged|demo|session|sessions|revisited|re-?recorded|alternate|version|vers[aã]o|mix|edit|extended|slowed"
    ),
    re.IGNORECASE,
)
# "(Part 2)" é outra música, não outra gravação: fica no título e na chave
# ("part. Fulano" é a participação, no pt-BR)
_PART_NUMBER = r"(?:\.?\s*\d+|\s+(?:[ivx]+|one|two|three|four|five))\s*[)\]]"
_PART = r"(?:part|pt)" + _PART_NUMBER
_GROUPED = re.compile(rf"\s*[(\[](?!\s*{_PART})[^()\[\]]*[)\]]", re.IGNORECASE)
# " - Ao Vivo em Lisboa" é a gravação; " - PR Dança Funk" é outra música
_SUFFIX = re.compile(
    r"\s+[-–]\s+(?=.*\b(?:ao vivo|en vivo|live|ac[uú]stico|acoustic|remaster\w*|vers\w+|edit|mix|original|single|mono|from)\b).*$",
    re.IGNORECASE,
)
_RECORDING = re.compile(r"\s+(?:ao vivo|en vivo|live|ac[uú]stico|acoustic)(?:\s.*)?$", re.IGNORECASE)
_FEATURED = re.compile(r"\s+(?:feat|ft|featuring)\.?\s.*$", re.IGNORECASE)
_EDITION = (
    r"(?:(?:official|explicit|clean|edited|main|lp|album|single|radio|original|stereo|mono|studio|version|edit|mix"
    r"|recording|\d{4}|7\"|12\")\s*)+"
)
_NOISE = re.compile(
    r"\s*[(\[](?:[^()\[\]]*\bremaster(?:ed|izado)?\b[^()\[\]]*|(?:feat|ft|featuring|with)\b\.?[^()\[\]]*|part\b(?!"
    + _PART_NUMBER
    + r")\.?[^()\[\]]*|from [^()\[\]]*|"
    + _EDITION
    + r")[)\]]|\s[-–]\s(?:[^-–]*\bremaster(?:ed|izado)?\b.*|"
    + _EDITION
    + r")$",
    re.IGNORECASE,
)


_ARTICLE = re.compile(r"^the\s+", re.IGNORECASE)
_AND = re.compile(r"\s+(?:e|y|and|&)\s+", re.IGNORECASE)  # as duplas: cada um escreve de um jeito


def song_title(title: str) -> str:
    """O título sem o que não muda a música ("(Remastered 2021)", "(feat. X)", "(From ...)", "(Single Version)"). "(Ao Vivo)" fica: é a gravação."""
    return _NOISE.sub("", title).strip() or title.strip()


def plain_title(title: str) -> str:
    """O nome da música sem o que diz a gravação: sem parênteses, sufixo ("- Ao Vivo em ...") nem participação."""
    return _RECORDING.sub("", without_guests(_SUFFIX.sub("", _GROUPED.sub(" ", title).strip()))).strip()


def without_guests(text: str) -> str:
    """O nome (de música ou de artista) sem o "feat. X" do fim."""
    return _FEATURED.sub("", text)


def song_base(title: str) -> str:
    """A música por trás de um título, para juntar as gravações dela: ``plain_title`` sem acento nem pontuação."""
    return fold(plain_title(title)) or fold(title) or title.casefold()


def fold(text: str) -> str:
    """O texto para comparar: sem caixa, acento, espaço nem pontuação."""
    return "".join(c for c in unicodedata.normalize("NFKD", text).casefold() if c.isalnum())


def artist_key(name: str) -> str:
    """O artista para comparar: "beatles" e "The Beatles", "Jorge e Mateus" e "Jorge & Mateus", "João Gomes feat. X" e "joao gomes" são o mesmo."""
    return fold(_AND.sub(" ", _ARTICLE.sub("", without_guests(name).strip()))) or name.strip().casefold()


def wanted_song(title: str, accepts: Collection[str] = ()) -> bool:
    """Fora: karaokê, cover, remix, versão acelerada e música de Natal; medley e versão lenta também, se não estão em ``accepts`` (``BY_GENRE``)."""
    if _UNWANTED.search(title) or _UNWANTED_ASIDE.search(title):
        return False
    return not any(words.search(title) for name, words in BY_GENRE.items() if name not in accepts)


def build_hits(
    hits: Iterable[Hit], per_artist: int, limit: int, skip: Iterable[str] = (), accepts: Collection[str] = ()
) -> list[Track]:
    """As músicas mais populares, da maior para a menor: uma gravação por música (a original antes da versão), até ``per_artist`` por artista e ``limit``.
    ``skip`` = músicas que não são do gênero apesar do artista (um sucesso de 2005 numa rádio dos anos 80). ``accepts``: ver ``wanted_song``."""
    skipped = {song_base(title) for title in skip}
    songs: dict[tuple[str, str], Hit] = {}
    for hit in hits:
        if not hit.artist.strip() or not hit.title.strip() or not wanted_song(hit.title, accepts):
            continue
        key = (fold(hit.artist) or hit.artist, song_base(hit.title))
        if key[1] in skipped:
            continue
        songs[key] = _best_recording(songs[key], hit) if key in songs else hit
    kept: list[Track] = []
    per: dict[str, int] = {}
    # a ordem de chegada desempata, então listas iguais dão o mesmo pool
    for (artist, _), hit in sorted(songs.items(), key=lambda item: -item[1].score):
        if per.get(artist, 0) < per_artist:
            per[artist] = per.get(artist, 0) + 1
            kept.append(Track(hit.artist, song_title(hit.title), hit.duration_ms))
    return kept[:limit]


def _best_recording(known: Hit, other: Hit) -> Hit:
    """De duas gravações da mesma música, a original (depois a mais tocada), com a popularidade da mais tocada: é a música que é conhecida."""
    best = max(known, other, key=lambda hit: (not _ALTERNATE.search(song_title(hit.title)), hit.score))
    return best._replace(score=max(known.score, other.score))


def artist_share(artists: int) -> int:
    """Quantas músicas de cada artista numa estação de artistas: com poucos artistas entram mais, para a estação não cansar."""
    return min(ARTISTS_PER_ARTIST_MAX, -(-ARTISTS_POOL_TARGET // max(1, artists)))


def of_genre(hits: Iterable[Hit], roster: Collection[int], strangers: Collection[int] | None) -> list[Hit]:
    """Da parada de um gênero, só quem é dele. ``roster`` = os artistas do gênero no catálogo, que sempre valem. ``strangers`` = os que são de fora (a lista
    do catálogo, os artistas de outro gênero e quem está na parada de um vizinho); ``None`` fecha a parada: só o ``roster`` passa."""
    return [h for h in hits if h.artist_id in roster or (strangers is not None and h.artist_id not in strangers)]


def popularity_weights(pool: Sequence[Track]) -> dict[tuple[str, str], float]:
    """O peso de cada faixa de um pool em ordem de popularidade: cai em linha reta de ``TOP_WEIGHT`` até ``TAIL_WEIGHT``."""
    step = (TOP_WEIGHT - TAIL_WEIGHT) / max(1, len(pool) - 1)
    return {track_key(track): TOP_WEIGHT - step * place for place, track in enumerate(pool)}
