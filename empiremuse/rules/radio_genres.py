"""O catálogo FIXO de gêneros das estações personalizadas (item 8, R5, contrato §1): validação pura de um dicionário (o arquivo é ``utils/radio/data/genres.json``).

Cada gênero tem um ``id`` estável, um ``group`` (``international`` ou ``brazilian``, os dois níveis do seletor) e a receita dos hits dele no Deezer:

- **artists** (12 a 20, ``{"id do Deezer": "nome"}``): os artistas grandes do gênero, de quem se pedem as músicas mais tocadas. O id evita homônimos;
- **chart** (opcional): a parada do gênero no Brasil. A parada traz gente de fora, então ou é **fechada** (``open`` falso: só passam os ``artists`` e os
  ``guests``, conhecidos que não gastam uma requisição cada) ou é **aberta** (as brasileiras, em que a parada É o gênero: passa todo mundo, menos os ``artists``
  dos gêneros de ``without``, os ``strangers`` (``{"id": "nome"}``, de fora pela leitura da parada) e quem também está na parada de um gênero de
  ``without_charts``; numa parada aberta, os ``guests`` são as exceções a essa última regra);
- **accepts** (opcional): o que é sucesso neste gênero e fica fora nos outros (``medley``, ``slowed``: ``radio_hits.BY_GENRE``);
- **skip** (opcional): títulos que não são do gênero apesar do artista (um sucesso de 2005 numa rádio dos anos 80).

O nome mostrado vem do i18n (``radio.genre.<id>``) e o do grupo de ``radio.genre.group.<group>``. Cada grupo cabe num select (até 24 gêneros). Nada de gênero
livre: o ``id`` de uma estação só vale se estiver aqui.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple

from empiremuse.rules.errors import RuleError

CATALOG_INVALID = "radio_catalog_invalid"
SCHEMA_VERSION = 2
GROUPS = ("international", "brazilian")
MAX_PER_GROUP = 24
MIN_ARTISTS, MAX_ARTISTS = 12, 20
MAX_GUESTS = 50
MAX_STRANGERS = 50
ACCEPTS = frozenset({"medley", "slowed"})  # as chaves de ``radio_hits.BY_GENRE``
NAME_LIMIT = 64

_ID = re.compile(r"[a-z][a-z0-9_]{1,23}")


class Artist(NamedTuple):
    id: int  # no Deezer
    name: str


class Chart(NamedTuple):
    id: int  # a parada do Deezer
    open: bool
    guests: frozenset[int] = frozenset()
    without: tuple[str, ...] = ()
    strangers: frozenset[int] = frozenset()
    without_charts: tuple[str, ...] = ()


class Genre(NamedTuple):
    id: str
    group: str
    artists: tuple[Artist, ...]
    chart: Chart | None = None
    skip: tuple[str, ...] = ()
    accepts: frozenset[str] = frozenset()


def _positive(raw: object) -> int | None:
    return int(raw) if isinstance(raw, str) and raw.isascii() and raw.isdigit() and int(raw) > 0 else None


def _artists(raw: object, low: int, high: int) -> tuple[Artist, ...] | None:
    """``{"id": "nome"}`` com entre ``low`` e ``high`` artistas de ids diferentes e nomes de 1 a 64 caracteres, sem controle."""
    if not isinstance(raw, Mapping) or not low <= len(raw) <= high:
        return None
    found: list[Artist] = []
    for key, value in raw.items():
        artist_id = _positive(key)
        name = value.strip() if isinstance(value, str) else ""
        if artist_id is None or not 1 <= len(name) <= NAME_LIMIT or any(ord(c) < 32 or ord(c) == 127 for c in name):
            return None
        found.append(Artist(artist_id, name))
    return tuple(found) if len({a.id for a in found}) == len(found) else None


def _chart(raw: object) -> Chart | None:
    if not isinstance(raw, Mapping):
        return None
    chart_id, is_open = raw.get("id"), raw.get("open")
    without, charts = raw.get("without", []), raw.get("without_charts", [])
    guests = _artists(raw.get("guests", {}), 0, MAX_GUESTS)
    strangers = _artists(raw.get("strangers", {}), 0, MAX_STRANGERS)
    if isinstance(chart_id, bool) or not isinstance(chart_id, int) or chart_id < 1 or not isinstance(is_open, bool):
        return None
    if guests is None or strangers is None or not (_names(without) and _names(charts)):
        return None
    if not is_open and (
        not guests or without or strangers or charts
    ):  # fechada: só os convidados, e não exclui ninguém
        return None
    if is_open and guests and not charts:  # aberta: o convidado é a exceção à parada do vizinho
        return None
    return Chart(
        chart_id,
        is_open,
        frozenset(a.id for a in guests),
        tuple(without),
        frozenset(a.id for a in strangers),
        tuple(charts),
    )


def _names(raw: object) -> bool:
    return isinstance(raw, list) and all(isinstance(name, str) for name in raw)


def check_catalog(raw: object) -> tuple[Genre, ...] | RuleError:
    """O catálogo validado, na ordem do arquivo; o primeiro defeito vira ``RuleError`` (``key`` = o id do gênero ou ``catalog``)."""
    if (
        not isinstance(raw, Mapping)
        or raw.get("version") != SCHEMA_VERSION
        or list(raw.get("groups", ())) != list(GROUPS)
    ):
        return RuleError(CATALOG_INVALID, "catalog")
    items = raw.get("genres")
    if not isinstance(items, list):
        return RuleError(CATALOG_INVALID, "catalog")
    genres: list[Genre] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, Mapping):
            return RuleError(CATALOG_INVALID, "catalog")
        gid, group = item.get("id"), item.get("group")
        if not isinstance(gid, str) or not _ID.fullmatch(gid) or gid in seen or group not in GROUPS:
            return RuleError(CATALOG_INVALID, str(gid)[:24])
        artists = _artists(item.get("artists"), MIN_ARTISTS, MAX_ARTISTS)
        chart = _chart(item["chart"]) if "chart" in item else None
        skip, accepts = item.get("skip", []), item.get("accepts", [])
        if not _names(skip) or not all(title.strip() for title in skip) or not _names(accepts):
            return RuleError(CATALOG_INVALID, gid)
        if not set(accepts) <= ACCEPTS:
            return RuleError(CATALOG_INVALID, gid)
        if artists is None or ("chart" in item and chart is None):
            return RuleError(CATALOG_INVALID, gid)
        seen.add(gid)
        genres.append(Genre(gid, group, artists, chart, tuple(skip), frozenset(accepts)))
    charted = {genre.id for genre in genres if genre.chart is not None}
    for genre in genres:
        if genre.chart is None:
            continue
        if not set(genre.chart.without) <= seen - {genre.id} or not set(genre.chart.without_charts) <= charted - {
            genre.id
        }:
            return RuleError(CATALOG_INVALID, genre.id)
    for group in GROUPS:
        if not 1 <= sum(1 for g in genres if g.group == group) <= MAX_PER_GROUP:
            return RuleError(CATALOG_INVALID, group)
    return tuple(genres)


def genre_groups(catalog: tuple[Genre, ...]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """``(grupo, (ids...))`` na ordem do seletor: primeiro ``international``, depois ``brazilian``."""
    return tuple((group, tuple(g.id for g in catalog if g.group == group)) for group in GROUPS)


def find_genre(catalog: tuple[Genre, ...], genre_id: object) -> Genre | None:
    return next((g for g in catalog if g.id == genre_id), None) if isinstance(genre_id, str) else None


CATALOG_FILE = Path(__file__).resolve().parent.parent / "utils" / "radio" / "data" / "genres.json"


@cache
def shipped_catalog() -> tuple[Genre, ...]:
    """O catálogo que vai no pacote, lido e validado uma vez por processo. Arquivo ausente ou inválido é erro de empacotamento: levanta ``ValueError``."""
    checked = check_catalog(json.loads(CATALOG_FILE.read_text(encoding="utf-8")))
    if isinstance(checked, RuleError):
        raise ValueError(f"catálogo de gêneros inválido ({checked.key})")
    return checked


def chart_strangers(genre: Genre) -> frozenset[int] | None:
    """Quem o catálogo deixa fora da parada aberta do gênero: os ``strangers`` e os artistas dos gêneros de ``without``. ``None`` = parada fechada (ou
    nenhuma). Quem está na parada de um vizinho (``without_charts``) só se sabe lendo a parada: ``DeezerFeed``."""
    if genre.chart is None or not genre.chart.open:
        return None
    return genre.chart.strangers | {a.id for g in shipped_catalog() if g.id in genre.chart.without for a in g.artists}


def neighbour_charts(genre: Genre) -> tuple[int, ...]:
    """As paradas de cujos artistas a parada aberta do gênero se afasta (``without_charts``)."""
    names = genre.chart.without_charts if genre.chart is not None else ()
    return tuple(g.chart.id for g in shipped_catalog() if g.id in names and g.chart is not None)
