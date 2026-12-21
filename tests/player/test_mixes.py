"""Os mixes da home (I8b): 8 por dia, iguais para todos, montados em segundo plano. O relógio é o do laço simulado."""

import asyncio
import logging
import re
from collections import Counter
from types import SimpleNamespace as NS

import pytest

from empiremuse.player import mixes as module
from empiremuse.player.mixes import RETRY_AFTER_S, Mixes
from empiremuse.rules.mixes import drawn, genres_from
from empiremuse.rules.radio_genres import Artist, Genre
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import artist_key
from empiremuse.utils.deezer_gate import REST_S, DeezerDown, DeezerGate
from empiremuse.utils.music.deezer_song import DeezerSong, DeezerSongs
from empiremuse.utils.radio.track_feed import FeedResult, FeedUnavailable
from empiremuse.utils.turns import Turn
from tests.support.simulated_loop import simulated_run

pytestmark = pytest.mark.critical

DAY_S = 24 * 3600
NOON = 1_797_854_400.0  # 2026-12-21 12:00 UTC
HALF_DAY = DAY_S / 2
CATALOG = tuple(
    Genre(f"{group[:3]}{n}", group, (Artist(n + 1, "A"),)) for group in ("international", "brazilian") for n in range(6)
)


class Radio:
    """As listas dos gêneros e a busca do Deezer; ``down`` e ``hold`` mudam no meio do teste."""

    def __init__(self, songs=60):
        self.songs, self.few, self.down, self.searched = songs, set(), False, []
        self.partial = set()  # os gêneros cuja lista veio sem a parte de algum artista
        self.loop = asyncio.get_running_loop()
        self.pool = NS(radio=NS(deezer=NS(genre_tracks=self.genre_tracks)), deezer_songs=NS(find=self.find))
        self.pool.deezer_gate = NS(rest_left=lambda: REST_S)
        self.mixes = Mixes(self.pool, wall_clock=lambda: NOON + self.loop.time())

    async def genre_tracks(self, genre):
        if self.down == "lists":
            raise FeedUnavailable
        count = 10 if genre.id in self.few else self.songs
        tracks = [Track(f"{genre.id} artista {n // 3}", f"{genre.id} música {n}") for n in range(count)]
        return FeedResult(tracks, complete=genre.id not in self.partial)

    async def find(self, name, turn, wait_s):
        assert turn is Turn.REFRESH  # nunca na frente de quem ouve ou olha
        self.searched.append((name, self.loop.time()))
        await asyncio.sleep(0.5)  # a vez na porta do Deezer
        if self.down:
            raise DeezerDown
        number = str(abs(hash(name.title)))
        cover = f"https://cdn-images.dzcdn.net/images/cover/{artist_key(name.artist)}/x.jpg".replace(" ", "-")
        return DeezerSong(
            number, 1, name.artist, name.title, 1000, f"https://www.deezer.com/track/{number}", cover, None
        )

    def shown(self):
        day, mixes = self.mixes.today()
        return day, list(mixes)


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    monkeypatch.setattr(module, "shipped_catalog", lambda: CATALOG)


def run(scene, **radio):
    async def whole():
        world = Radio(**radio)
        try:
            return await scene(world)
        finally:
            world.mixes.stop()

    return simulated_run(whole())


# ---------------------------------------------------------------------- regra pura


def test_the_genres_take_turns_and_all_come_before_one_repeats():
    genres = list("abcdefghijkl")

    days = [genres_from(day, genres)[:4] for day in ("2026-12-21", "2026-12-22", "2026-12-23")]

    assert sorted(genre for day in days for genre in day) == genres
    assert sorted(genres_from("2026-12-21", genres)) == genres  # os outros são a reserva


def test_the_same_day_and_genre_give_the_same_order_and_each_song_once():
    hits = [Track(f"a{n}", f"m{n}") for n in range(50)]
    first = list(drawn("2026-12-21", "rock", hits))

    assert first == list(drawn("2026-12-21", "rock", hits)) and sorted(first) == sorted(hits)
    assert first != list(drawn("2026-12-22", "rock", hits)) and first != list(drawn("2026-12-21", "pop", hits))


# ---------------------------------------------------------------------- montagem


def test_eight_mixes_of_thirty_songs_built_slowly_and_each_shown_when_ready():
    async def scene(world):
        world.mixes.start(world.loop)
        await asyncio.sleep(20)
        partial = world.shown()
        await asyncio.sleep(400)
        return partial, world.mixes.today(), world.searched

    partial, (day, mixes), searched = run(scene)

    assert partial[0] == day == "2026-12-21" and 0 < len(partial[1]) < 8
    assert Counter(name[:3] for name in mixes) == {"int": 4, "bra": 4}
    for mix in mixes.values():
        assert len(mix.songs) == 30
        assert len({song.url for song in mix.songs}) == len(mix.songs)
        assert max(Counter(song.author for song in mix.songs).values()) <= 2
        assert len({song.cover_url for song in mix.covers}) == 4 and mix.duration_ms == 1000 * len(mix.songs)
    times = [at for _, at in searched]
    assert min(later - at for at, later in zip(times, times[1:], strict=False)) >= 0.5


def test_a_request_never_starts_a_build():
    async def scene(world):
        before = world.shown()
        await asyncio.sleep(60)
        return before, world.searched

    assert run(scene) == (("2026-12-21", []), [])


def test_the_genre_with_few_songs_gives_its_place_to_the_next_of_the_group():
    async def scene(world):
        first, *_, reserve, _ = genres_from("2026-12-21", [genre.id for genre in CATALOG[:6]])
        world.few = {first}
        world.mixes.start(world.loop)
        await asyncio.sleep(400)
        return first, reserve, world.shown()[1]

    first, reserve, shown = run(scene)

    assert first not in shown and reserve in shown and len(shown) == 8


def test_two_names_of_the_same_song_are_one_and_sixty_names_at_most_are_tried():
    async def scene(world):
        find = world.find

        async def half(name, turn, wait_s):
            found = await find(name, turn, wait_s)
            return found._replace(id="igual") if len(world.searched) % 2 else None if len(world.searched) % 4 else found

        world.pool.deezer_songs.find = half
        world.mixes.start(world.loop)
        await asyncio.sleep(100)
        return Counter(name.title.split()[0] for name, _ in world.searched), world.shown()[1]

    tried, shown = run(scene, songs=400)

    assert max(tried.values()) == 60 and shown  # 15 próprias e a repetida, uma vez


def test_yesterdays_stay_until_all_of_today_are_ready():
    async def scene(world):
        world.mixes.start(world.loop)
        await asyncio.sleep(HALF_DAY + 30)
        during = world.shown()
        await asyncio.sleep(400)
        return during, world.shown()

    during, after = run(scene)

    assert (during[0], len(during[1])) == ("2026-12-21", 8) and (after[0], len(after[1])) == ("2026-12-22", 8)
    assert during[1] != after[1]


def test_the_day_that_turns_in_the_middle_starts_the_next_one():
    async def scene(world):
        await asyncio.sleep(HALF_DAY - 30)
        world.mixes.start(world.loop)
        await asyncio.sleep(29)
        before = world.shown()
        await asyncio.sleep(400)
        return before, world.shown()

    before, after = run(scene)

    assert before[0] == "2026-12-21" and before[1]
    assert after[0] == "2026-12-22" and len(after[1]) == 8


@pytest.mark.regression
def test_a_genre_short_because_its_list_came_incomplete_is_tried_again():
    """PR 324 (CodeRabbit): a lista curta por uma falha deixava o gênero de fora o dia inteiro, mesmo depois de a fonte voltar."""

    async def scene(world):
        world.few = world.partial = {genre.id for genre in CATALOG}
        world.mixes.start(world.loop)
        await asyncio.sleep(120)
        before = world.shown()[1]
        world.few = world.partial = set()
        await asyncio.sleep(RETRY_AFTER_S + 600)
        return before, world.shown()[1]

    before, after = run(scene)

    assert before == [] and len(after) == 8


@pytest.mark.parametrize("down", ["lists", "searches"])
def test_a_source_down_keeps_what_is_ready_and_is_asked_again_in_half_an_hour(down, caplog):
    async def scene(world):
        world.mixes.start(world.loop)
        await asyncio.sleep(20)
        world.down = down
        await asyncio.sleep(180)
        kept, asked = world.shown()[1], len(world.searched)
        await asyncio.sleep(RETRY_AFTER_S - 120)
        quiet = len(world.searched) == asked
        world.down = False
        await asyncio.sleep(600)
        return kept, quiet, world.shown()[1]

    with caplog.at_level(logging.DEBUG):
        kept, quiet, after = run(scene)

    assert 0 < len(kept) < 8 and quiet and len(after) == 8 and after[: len(kept)] == kept
    assert "música" not in caplog.text


@pytest.mark.regression
def test_one_name_that_times_out_costs_one_rest_and_the_build_goes_on():
    """A porta e a montagem não esperam o mesmo descanso duas vezes."""

    async def scene(world):
        requests, at = [], []

        async def request(path, params):
            requests.append(params["q"])
            at.append(world.loop.time())
            if params["q"] == requests[0]:
                raise TimeoutError
            artist, title = re.fullmatch(r"(.+ artista \d+) (.+)", params["q"]).groups()
            return {"data": [{"id": len(requests), "title": title, "artist": {"id": 1, "name": artist}}]}

        gate = world.pool.deezer_gate = DeezerGate(request, clock=world.loop.time)
        world.pool.deezer_songs = DeezerSongs(gate, clock=world.loop.time)
        async with asyncio.timeout(600):
            await world.mixes._build(world.shown()[0])
        return len(world.shown()[1]), at[1] - at[0]

    ready, rested = run(scene)

    assert ready == 8 and REST_S <= rested <= REST_S + 2


def test_the_hardreset_empties_the_shelf_and_builds_again():
    async def scene(world):
        world.mixes.start(world.loop)
        await asyncio.sleep(400)
        world.mixes.forget_all()
        empty = world.shown()[1]
        await asyncio.sleep(400)
        return empty, len(world.shown()[1])

    assert run(scene) == ([], 8)
