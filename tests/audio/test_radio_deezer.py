"""Os hits de um gênero pelo Deezer: quem entra pela parada, cache, e a fonte fora sem derrubar a rádio. Sem rede: o ``fetch`` é um dublê."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from empiremuse.rules import radio_genres
from empiremuse.rules.radio_genres import Artist, Chart, Genre
from empiremuse.utils.radio.deezer_feed import DeezerFeed, DeezerUnavailable
from empiremuse.utils.radio.track_feed import FRESH_S, STALE_S
from tests.persistence.test_radio_store import FakeDb

pytestmark = pytest.mark.critical

NEIGHBOUR = Genre("vizinho", "brazilian", (Artist(7, "Vizinho"),))
CLOSED = Genre("fechado", "international", (Artist(1, "Um"), Artist(2, "Dois")), Chart(90, False, frozenset({3})))
OPEN = Genre("aberto", "brazilian", (Artist(1, "Um"), Artist(2, "Dois")), Chart(90, True, without=("vizinho",)))


def page(*songs):
    return {"data": [{"title": t, "rank": r, "artist": {"id": i, "name": n}} for i, n, t, r in songs]}


PAGES = {
    "artist/1/top": page((1, "Um", "Grande", 900), (9, "Alheio", "Participação", 990), (1, "Um", "Média", 500)),
    "artist/2/top": page((2, "Dois", "Clássico", 700)),
    "chart/90/tracks": page((7, "Vizinho", "Intruso", 980), (3, "Três", "Do momento", 800), (4, "Quatro", "Nova", 600)),
}
# A parada aberta que se afasta da parada do vizinho: "Quatro" está nas duas (de fora), "Cinco" também, mas é a exceção (``guests``); "Seis" é da lista.
CHARTED = Genre(
    "com-vizinho",
    "brazilian",
    (Artist(1, "Um"),),
    Chart(90, True, frozenset({5}), strangers=frozenset({6}), without_charts=("vizinho-com-parada",)),
    skip=("Média",),
    accepts=frozenset({"medley"}),
)
CHARTED_NEIGHBOUR = Genre("vizinho-com-parada", "brazilian", (Artist(8, "Oito"),), Chart(91, True))
CHARTED_PAGES = {
    "chart/90/tracks": page(
        (3, "Três", "Do gênero", 800),
        (4, "Quatro", "De fora", 990),
        (5, "Cinco", "Exceção", 600),
        (6, "Seis", "Da lista", 995),
        (3, "Três", "Medley da Casa", 700),
    ),
    "chart/91/tracks": page((4, "Quatro", "Outra", 100), (5, "Cinco", "Mais uma", 90), (1, "Um", "Dueto", 80)),
}
ERROR = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}


class World:
    def __init__(self, monkeypatch):
        self.pages, self.calls, self.now = dict(PAGES), [], 1_000_000.0
        self.db = FakeDb()
        self.feed = DeezerFeed(
            SimpleNamespace(database=self.db),
            fetch=self.fetch,
            clock=self.clock,
            sleep=self.sleep,
            monotonic=self.clock,
        )
        monkeypatch.setattr(
            radio_genres, "shipped_catalog", lambda: (CLOSED, OPEN, NEIGHBOUR, CHARTED, CHARTED_NEIGHBOUR)
        )

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds

    async def fetch(self, path, params):
        self.calls.append(path)
        await asyncio.sleep(0)
        answer = self.pages[path]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def titles(self, genre):
        return [t.title for t in (await self.feed.genre_tracks(genre)).tracks]


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


@pytest.mark.asyncio
async def test_classics_and_chart_come_together_by_popularity_without_the_outsiders(world):
    assert await world.titles(CLOSED) == [
        "Grande",
        "Do momento",
        "Clássico",
        "Média",
    ]  # "Nova": ninguém conhece o artista
    assert await world.titles(OPEN) == ["Grande", "Do momento", "Clássico", "Nova", "Média"]


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [DeezerUnavailable(), ERROR, {"data": []}, {"data": ["x", {"title": 5}]}])
async def test_deezer_down_the_last_good_list_goes_on_up_to_seven_days(world, broken):
    good = await world.titles(OPEN)
    world.pages = dict.fromkeys(PAGES, broken)
    world.now += FRESH_S + 1

    assert await world.titles(OPEN) == good

    world.now += STALE_S
    with pytest.raises(DeezerUnavailable):
        await world.titles(OPEN)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_who_is_in_the_chart_of_a_neighbour_stays_out_and_the_roster_stays(world):
    """T-1108: a parada de piseiro traz funk de quem não está no catálogo, e ele está na parada de funk do mesmo dia."""
    world.pages.update(CHARTED_PAGES)

    assert await world.titles(CHARTED) == [
        "Grande",
        "Do gênero",
        "Medley da Casa",  # este gênero aceita medley
        "Exceção",
    ]  # "Média": está no ``skip`` do gênero


@pytest.mark.asyncio
async def test_without_the_chart_of_the_neighbour_only_the_known_enter(world):
    world.pages.update(CHARTED_PAGES, **{"chart/91/tracks": DeezerUnavailable()})

    result = await world.feed.genre_tracks(CHARTED)

    assert [t.title for t in result.tracks] == ["Grande", "Exceção"] and result.complete is False


@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("genre", "pages", "path"),
    [
        (OPEN, {}, "artist/2/top"),
        (OPEN, {}, "chart/90/tracks"),
        (CHARTED, CHARTED_PAGES, "chart/91/tracks"),  # a do vizinho
    ],
)
async def test_an_old_list_that_stands_in_for_a_failure_is_not_a_complete_answer(world, genre, pages, path):
    """T-1108: com a lista velha a rádio dizia "completo" e só voltava a perguntar em 24 h."""
    world.pages.update(pages)
    fresh = await world.titles(genre)
    world.pages[path] = DeezerUnavailable()
    world.now += FRESH_S + 1

    result = await world.feed.genre_tracks(genre)

    assert [t.title for t in result.tracks] == fresh and result.complete is False


@pytest.mark.asyncio
async def test_a_hostile_title_from_deezer_does_not_enter(world):
    world.pages["artist/2/top"] = page((2, "Dois", "Clás\u202esico", 700), (2, "Dois", "t" * 101, 650))

    assert await world.titles(CLOSED) == ["Grande", "Do momento", "Média"]


@pytest.mark.asyncio
async def test_one_list_that_fails_does_not_drop_the_station(world):
    world.pages["chart/90/tracks"] = DeezerUnavailable()
    world.pages["artist/2/top"] = DeezerUnavailable()

    result = await world.feed.genre_tracks(OPEN)

    assert [t.title for t in result.tracks] == ["Grande", "Média"] and result.complete is False


@pytest.mark.asyncio
async def test_radios_that_start_together_share_the_requests(world):
    await asyncio.gather(*(world.titles(OPEN) for _ in range(5)))

    assert sorted(world.calls) == sorted(PAGES)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_lists_the_version_before_saved_stay_as_they_are_for_a_rollback(world):
    """Ela lê só linhas de 4 campos: uma de 5 na chave dela deixaria a rádio sem músicas por 24 h."""
    await world.titles(OPEN)
    ((name, table),) = world.db.tables.items()
    old = {
        key.replace("deezer2:", "deezer:"): {**doc, "tracks": [["Um", "Grande", 900, 1]]} for key, doc in table.items()
    }
    world.db.tables[name] = saved = deepcopy(old)

    assert len(await world.titles(OPEN)) == 5

    assert old and {key: saved[key] for key in old} == old
