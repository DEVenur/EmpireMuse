"""Os hits de um gênero pelo Deezer: quem entra pela parada, cache, e a fonte fora sem derrubar a rádio. Sem rede: o ``fetch`` é um dublê."""

import asyncio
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
        monkeypatch.setattr(radio_genres, "shipped_catalog", lambda: (CLOSED, OPEN, NEIGHBOUR))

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
