"""Os nomes de uma música: artista e título lidos do que o player tem, a chave que junta as gravações dela e o que não é a gravação pedida.

Regra pura. O Last.fm e o Deezer só conhecem nomes, e o que toca vem de vários sites: um vídeo traz o canal no lugar do artista e o clipe no título.
"""

from __future__ import annotations

import re
import unicodedata

from empiremuse.rules.node_links import SOUNDCLOUD, YOUTUBE
from empiremuse.rules.radio_hits import artist_key, fold, plain_title, song_base, song_title, without_guests
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.text import clean_title

NAME_MAX = 100
READ_MAX = 500  # do texto de fora, antes das expressões, que num texto enorme custam o quadrado do tamanho
SongKey = tuple[str, str]

# As gravações que só entram quando o pedido é uma delas (procuradas no texto sem acento e em minúsculas).
_WORD = r"(?<![a-z0-9])(?:{})(?![a-z0-9])"
_MARKS = {
    "live": re.compile(_WORD.format(r"live|ao[- ]vivo|en[- ]vivo|en directo")),
    "cover": re.compile(_WORD.format(r"covers?|covered by|tributes?|tributo|made famous by|originally performed by|in the style of")),
    "karaoke": re.compile(_WORD.format(r"karaoke|playback|instrumental|backing track")),
    "altered": re.compile(_WORD.format(r"nightcore|8d|mashup|compilation|mixed|extended?|slowed|sped up")),
}  # fmt: skip
_IN_THE_NAME = ("live", "cover")  # palavras que também dão nome a músicas ("Live Forever"): só valem fora do nome

_UPLOADS = frozenset({YOUTUBE, SOUNDCLOUD})  # o "artista" destes sites é quem enviou
_TOPIC = re.compile(
    r"\s+-\s+topic$", re.IGNORECASE
)  # o canal automático do YouTube: o artista e o título já vêm certos
_LABEL_CHANNEL = "release"  # "Release - Topic": o canal automático sem artista
_CHANNEL = re.compile(r"\s*(?:vevo|(?:canal )?oficial|official(?: channel| music)?)$", re.IGNORECASE)
_DASH = re.compile(r"\s+[-–—]\s+")
_CLIP = re.compile(
    r"\s*[(\[][^()\[\]]*\b(?:official|oficial|video|v[ií]deo|clipe|clip|lyrics?|letra|legendad[oa]|[aá]udio|visuali[sz]er|hd|hq|4k|mv)\b[^()\[\]]*[)\]]",
    re.IGNORECASE,
)
_AFTER_BAR = re.compile(r"\s*[|｜].*$")
_ONLY_RECORDING = re.compile(
    r"(?:ao vivo|en vivo|live|ac[uú]stico|acoustic)(?:\s+(?:em|en|in|at|no|na|from)\b.*)?", re.IGNORECASE
)
_OTHER_ARTISTS = re.compile(r",\s+(?!the\b).*$", re.IGNORECASE)  # "Tyler, The Creator" é um nome só


def _plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text).casefold() if not unicodedata.combining(c))


def _marks(text: str) -> set[str]:
    return {name for name, words in _MARKS.items() if words.search(text)}


_NOT_WORD = re.compile(r"[\W_]+")


def _words(text: str) -> str:
    """O texto sem acento, caixa nem pontuação, uma palavra por espaço e com espaço nas pontas: "Live-Forever" e "Live Forever" são o mesmo nome."""
    return f" {' '.join(_NOT_WORD.sub(' ', _plain(text)).split())} "


def _without(text: str, known: str) -> str:
    return text.replace(known, " ") if known.strip() else text


def _without_artist(title: str, artist: str) -> str:
    """O artista só sai como um lado de "Artista - Música": em "Lightning Crashes (Live)", da banda Live, o "live" é a gravação."""
    sides = _DASH.split(title, maxsplit=1)
    return " ".join(side for side in sides if len(sides) < 2 or artist_key(side) != artist_key(artist))


def other_recording(asked: Track, found: str, by: str = "") -> bool:
    """``found`` (o título, e ``by`` quem enviou) é ao vivo, cover ou karaokê e o pedido não é. O nome da música e o do artista não contam: "Live
    Forever" não pede um ao vivo."""
    name = _words(plain_title(asked.title))
    text = _without(_words(_without_artist(found, asked.artist)), name) + _without(_words(by), _words(asked.artist))
    wanted = _without(_words(_without_artist(asked.title, asked.artist)), name)
    return bool(_marks(text) - _marks(wanted))


def recording_marks(song: Track) -> set[str]:
    """O que a gravação ``song`` é além da de estúdio, para comparar músicas diferentes."""
    whole = _plain(song.title)
    rest = whole.replace(_plain(plain_title(song.title)), " ", 1)
    return {mark for mark in _marks(whole) if mark not in _IN_THE_NAME} | (_marks(rest) & set(_IN_THE_NAME))


def song_key(song: Track) -> SongKey:
    """A identidade de uma música nas janelas e recusas: todas as gravações dela são uma só."""
    return artist_key(song.artist), song_base(song.title)


def same_song(asked: Track, found: Track) -> bool:
    """O mesmo artista e o mesmo título, sem contar caixa, acento, pontuação, "feat." e edição (remaster); a gravação também é a mesma."""

    def names(song: Track) -> tuple[str, str]:
        return artist_key(song.artist), fold(without_guests(song_title(song.title)))

    return names(asked) == names(found) and not other_recording(asked, found.title)


def _split_upload(uploader: str, title: str) -> tuple[str, str]:
    """``(artista, título)`` de um envio. "Artista - Música" quase sempre; se o canal é o lado direito, é "Música - Artista"."""
    if _TOPIC.search(uploader):
        artist = _TOPIC.sub("", uploader)
        if artist.casefold() != _LABEL_CHANNEL:
            return artist, title
        uploader = ""
    channel = _CHANNEL.sub("", uploader).strip()
    clean = _AFTER_BAR.sub("", _CLIP.sub(lambda part: part[0] if _marks(_plain(part[0])) else "", title)).strip()
    sides = _DASH.split(clean, maxsplit=1)
    if len(sides) < 2 or _ONLY_RECORDING.fullmatch(sides[1]):
        return channel, clean
    left, right = sides
    return (right, left) if fold(channel) and fold(right) == fold(channel) else (left, right)


def read_names(source: str, artist: str, title: str) -> Track | None:
    """O artista principal e o título de uma faixa de ``source``, ou ``None`` se não dá para saber (ou o texto não serve)."""
    artist, title = artist[:READ_MAX], title[:READ_MAX]
    if source in _UPLOADS:
        artist, title = _split_upload(artist, title)
    name = clean_title(without_guests(_OTHER_ARTISTS.sub("", artist)), 1, NAME_MAX)
    song = clean_title(song_title(title), 1, NAME_MAX)
    return Track(name, song) if name and song else None
