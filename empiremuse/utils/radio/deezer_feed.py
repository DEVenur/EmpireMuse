"""Os hits de um gênero pronto e as maiores músicas de um artista digitado, para a rádio personalizada, pela API pública do Deezer (sem chave).

Um gênero junta duas listas, cada uma com a popularidade de agora (``rank``) que o Deezer dá a cada música:

- as músicas mais tocadas de cada artista grande do gênero (``artist/<id>/top``): os clássicos e o que eles lançaram agora;
- a parada do gênero no Brasil (``chart/<id>/tracks``), se o catálogo indica uma: o que está nas paradas. Quem não é do gênero sai (``rules.radio_hits.of_genre``).

De um artista digitado: o de mesmo nome com mais fãs (``search/artist``) e as mais tocadas dele. As participações ficam: há quem quase só tenha sucesso
assim (MC Ryan SP tem 6 músicas próprias entre as 40 maiores). Quem junta os artistas de uma estação é ``artist_hits.py``.

Balde, cache, corpo e log: ``track_feed.py``. O texto de fora passa por ``clean_title``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

from empiremuse.rules.radio_genres import Genre, chart_strangers, neighbour_charts
from empiremuse.rules.radio_hits import GENRE_PER_ARTIST, GENRE_POOL_MAX, Hit, artist_key, build_hits, of_genre
from empiremuse.rules.radio_station import normalize_name
from empiremuse.rules.text import clean_title
from empiremuse.utils.radio.track_feed import TEXT_LIMIT, FeedResult, FeedUnavailable, Listed, Row, TrackFeed

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

DEEZER_URL = "https://api.deezer.com/"
ARTIST_LIMIT = 25  # pedidas por artista: sobra para tirar as versões repetidas e as participações
CHART_LIMIT = 100
TYPED_ARTIST_LIMIT = 40  # estação de artistas: até 20 de cada
NAMES_LIMIT = 5

Fetch = Callable[[str, dict[str, str]], Awaitable[Mapping[str, Any]]]


class DeezerUnavailable(FeedUnavailable):
    pass


def _number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse(items: object) -> list[Row]:
    """``[id do artista, artista, título, popularidade]`` de cada música válida; o que não tem essa forma é ignorado."""
    found: list[Row] = []
    for item in items if isinstance(items, list) else []:
        artist = item.get("artist") if isinstance(item, Mapping) else None
        if not isinstance(artist, Mapping):
            continue
        artist_id, rank = _number(artist.get("id")), _number(item.get("rank"))
        name, title = clean_title(artist.get("name"), 1, TEXT_LIMIT), clean_title(item.get("title"), 1, TEXT_LIMIT)
        if artist_id is not None and rank is not None and name and title:
            found.append([artist_id, name, title, rank])
    return found


class DeezerFeed(TrackFeed):
    source = "Deezer"
    unavailable = DeezerUnavailable

    def __init__(self, pool: BotPool, *, fetch: Fetch | None = None, **clocks: Any) -> None:
        super().__init__(pool, **clocks)
        self._fetch = fetch or self._http_json

    async def _http_json(self, path: str, params: dict[str, str]) -> Mapping[str, Any]:
        return await self._get_json(DEEZER_URL + path, params)

    async def _hits(self, key: str, path: str, limit: int, *, may_be_empty: bool = False) -> tuple[list[Hit], bool]:
        """``(músicas, de agora)``: falso no segundo = o Deezer falhou e esta é a última lista boa."""

        async def load() -> Listed:
            await self._take()
            data = await self._fetch(path, {"limit": str(limit)})
            rows = _parse(data.get("data"))
            # o Deezer responde 200 também no erro (limite, id que sumiu): a última lista boa não pode ser trocada por nada
            if not rows and not (may_be_empty and data.get("data") == []):
                raise DeezerUnavailable
            return Listed(rows)

        listed = await self._rows(f"deezer2:{key}", load)
        return [Hit(*row[:4]) for row in listed.rows if len(row) >= 4], not listed.stale

    async def _artist_id(self, name: str) -> tuple[int | None, bool]:
        """``(artista, velho)``: o de mesmo nome com mais fãs (``None`` = o Deezer respondeu e não tem ninguém com esse nome); ``velho`` = o Deezer falhou
        agora e o nome veio da última resposta boa."""

        async def load() -> Listed:
            await self._take()
            data = await self._fetch("search/artist", {"q": name, "limit": str(NAMES_LIMIT)})
            found = data.get("data")
            if not isinstance(found, list):  # 200 com ``error``
                raise DeezerUnavailable
            same = [
                (_number(item.get("nb_fan")) or 0, artist_id)
                for item in found
                if isinstance(item, Mapping)
                and (artist_id := _number(item.get("id"))) is not None
                and artist_key(str(item.get("name"))) == artist_key(name)
            ]
            return Listed([[max(same)[1]]]) if same else Listed([], unknown=True)

        listed = await self._rows(f"deezer2:name:{normalize_name(name)}", load)
        if listed.rows:
            return int(listed.rows[0][0]), listed.stale
        if listed.stale:  # "não conhece" de ontem, com o Deezer fora agora, não é resposta
            raise DeezerUnavailable
        return None, False

    async def artist_hits(self, name: str) -> tuple[list[Hit], Listed]:
        """``(músicas, lista)`` do artista ``name``, com a nota pelo lugar na lista DELE (como no Last.fm); ``unknown`` = o Deezer não o conhece."""
        artist_id, name_stale = await self._artist_id(name)
        if artist_id is None:
            return [], Listed([], unknown=True)
        path = f"artist/{artist_id}/top"
        hits, fresh = await self._hits(f"artist40:{artist_id}", path, TYPED_ARTIST_LIMIT, may_be_empty=True)
        return [hit._replace(score=-place) for place, hit in enumerate(hits)], Listed([], stale=name_stale or not fresh)

    async def _chart(self, chart_id: int) -> tuple[list[Hit], bool]:
        return await self._hits(f"chart:{chart_id}", f"chart/{chart_id}/tracks", CHART_LIMIT)

    async def _charted(self, genre: Genre, roster: set[int]) -> tuple[list[Hit], bool]:
        """Da parada do gênero, quem é dele. Sem a parada de um vizinho não se sabe quem é de fora: passam só os conhecidos."""
        if genre.chart is None:
            return [], True
        known, strangers = roster | genre.chart.guests, chart_strangers(genre)
        try:
            hits, complete = await self._chart(genre.chart.id)
        except DeezerUnavailable:
            return [], False
        for chart_id in neighbour_charts(genre):
            try:
                neighbours, fresh = await self._chart(chart_id)
            except DeezerUnavailable:
                strangers, complete = None, False
                break
            complete = complete and fresh
            strangers = (strangers or frozenset()) | {hit.artist_id for hit in neighbours}
        return of_genre(hits, known, strangers), complete

    async def genre_tracks(self, genre: Genre) -> FeedResult:
        """Os hits do gênero, do maior para o menor. Uma lista que o Deezer não entregou agora não derruba a estação: vale o resto. Só se NADA veio é
        que ``DeezerUnavailable`` sobe."""
        roster = {artist.id for artist in genre.artists}
        hits: list[Hit] = []
        complete = True
        for artist_id in roster:
            try:
                found, fresh = await self._hits(f"artist:{artist_id}", f"artist/{artist_id}/top", ARTIST_LIMIT)
            except DeezerUnavailable:
                complete = False
                continue
            complete = complete and fresh
            hits.extend(of_genre(found, roster, None))  # participação na música de outro artista: é dele, não do gênero
        charted, fresh = await self._charted(genre, roster)
        tracks = build_hits([*hits, *charted], GENRE_PER_ARTIST, GENRE_POOL_MAX, genre.skip, genre.accepts)
        if not tracks:
            raise DeezerUnavailable
        return FeedResult(tracks, complete=complete and fresh)
