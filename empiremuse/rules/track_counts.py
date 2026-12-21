"""As mais tocadas no bot inteiro (contrato do player, I8): o que conta, a chave da música e o que aparece na lista. Regra pura.

A contagem é só da música e do dia em UTC. Um servidor soma no máximo 1 por música e dia, e a lista só mostra quem tem ``SHOWN_FROM``
em ``WINDOW_DAYS`` dias já fechados: com até 7 de um servidor, são precisos pelo menos três deles. A ordem é por degraus de ``STEP``, mais
do que um servidor soma, e o que toca hoje só aparece amanhã (PT-35). O documento vem do banco, então é lido como texto de fora.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional
from urllib.parse import unquote

from empiremuse.rules.node_links import SOUNDCLOUD
from empiremuse.rules.player_links import BANDCAMP, DESTINATION_MAX, PlayerLink, read_track_link
from empiremuse.rules.user_playlists import Item

WINDOW_DAYS = 7  # os dias fechados antes de hoje
KEEP_DAYS = 35
SHOWN_FROM = STEP = 15
RANKED_MAX = 500  # as lidas do banco: sobra para o dono esconder muitas sem a lista encurtar
LIST_MAX, LIST_MIN = 50, 10  # com menos de ``LIST_MIN`` músicas a lista inteira some
HEARD_MIN_S, HEARD_ENOUGH_S = 30, 240

_KEY = re.compile(r"[0-9a-f]{32}", re.ASCII)
_SECRET_PATH = re.compile(r"/s-[a-z0-9]")
_BY_NAME = frozenset(
    {SOUNDCLOUD, BANDCAMP}
)  # a faixa é o caminho inteiro, sem diferenciar maiúsculas; nos outros sites é o último id


def public_link(raw: object) -> Optional[PlayerLink]:
    """O link da faixa, se ele é de um dos sites conhecidos e não é secreto; ``None`` também para o áudio direto e a rádio.

    O vídeo não listado do YouTube não se reconhece pelo link: quem o segura é ``SHOWN_FROM`` e a lista de escondidas do dono.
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


def song_key(link: PlayerLink) -> str:
    """A mesma faixa tem a mesma chave por qualquer endereço do site (o do YouTube Music é o do YouTube)."""
    track_id = link.url.lower() if link.source in _BY_NAME else re.split(r"[/=]", link.url)[-1]
    return hashlib.sha256(f"{link.source}\0{track_id}".encode()).hexdigest()[:32]


def is_key(text: object) -> bool:
    return isinstance(text, str) and _KEY.fullmatch(text) is not None


def heard_enough(heard_s: float, duration_ms: int) -> bool:
    """Pelo menos 30 s e metade da faixa, ou 4 minutos. Sem duração conhecida (0) só valem os 4 minutos."""
    half_s = duration_ms / 2000 if duration_ms > 0 else HEARD_ENOUGH_S
    return heard_s >= max(HEARD_MIN_S, min(half_s, HEARD_ENOUGH_S))


# ---------------------------------------------------------------------- dias


def day_of(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, UTC).date().isoformat()


def days_before(day: str, days: int) -> str:
    return (date.fromisoformat(day) - timedelta(days=days)).isoformat()


def expires_at(day: str) -> datetime:
    """Quando o documento do dia sai do banco: sai do dia, não da hora em que a música tocou."""
    return datetime.fromisoformat(day).replace(tzinfo=UTC) + timedelta(days=KEEP_DAYS)


def next_day_in(epoch_s: float) -> float:
    """Segundos até a próxima meia-noite UTC."""
    tomorrow = datetime.fromisoformat(day_of(epoch_s)).replace(tzinfo=UTC) + timedelta(days=1)
    return tomorrow.timestamp() - epoch_s


# ---------------------------------------------------------------------- documento e lista


def doc_id(day: str, key: str) -> str:
    return f"{day}:{key}"


def to_doc(song: Item, day: str) -> dict[str, Any]:
    """O que fica guardado além de ``n``: só fatos da música e o dia. ``song.item_id`` é a chave."""
    fields = {name: value for name, value in asdict(song).items() if name != "item_id" and value is not None}
    return {"day": day, **fields}


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _read_song(doc: Mapping[str, Any], key: str) -> Optional[Item]:
    """A música do documento; ``None`` se o link não é mais aceito ou não é o da chave (a de uma escondida com o link trocado)."""
    link = public_link(doc.get("url"))
    if link is None or song_key(link) != key:
        return None
    return Item(
        key,
        link.source,
        _text(doc.get("title")),
        _text(doc.get("author")),
        _count(doc.get("duration_ms")),
        link.url,
        _text(doc.get("cover_url")) or None,
    )


def ranking(totals: Mapping[str, int], today: str, salt: bytes) -> list[str]:
    """As chaves com ``SHOWN_FROM`` ou mais, na ordem da lista: por degraus de ``STEP``, os de cima primeiro. Dentro do degrau a ordem é a de um
    hash do dia, da chave e do ``salt``, que não diz qual delas tocou mais; o ``salt`` é secreto, para ninguém o refazer e ver os degraus."""

    def place(key: str) -> tuple[int, str]:
        return -(totals[key] // STEP), hashlib.sha256(salt + f"{days_before(today, 1)}\0{key}".encode()).hexdigest()

    return sorted((key for key, total in totals.items() if is_key(key) and total >= SHOWN_FROM), key=place)[:RANKED_MAX]


def read_songs(order: Iterable[str], docs: Iterable[Mapping[str, Any]]) -> tuple[Item, ...]:
    """As músicas de ``order``, lidas dos documentos; a que não tem um documento aceito sai."""
    by_key = {_text(doc.get("_id")).partition(":")[2]: doc for doc in docs}
    songs = (_read_song(by_key[key], key) for key in order if key in by_key)
    return tuple(song for song in songs if song is not None)


def shown(songs: Iterable[Item], hidden: Collection[str]) -> tuple[Item, ...]:
    """A lista que todos veem, sem as escondidas pelo dono; vazia se sobram menos de ``LIST_MIN``."""
    left = tuple(song for song in songs if song.item_id not in hidden)
    return left[:LIST_MAX] if len(left) >= LIST_MIN else ()
