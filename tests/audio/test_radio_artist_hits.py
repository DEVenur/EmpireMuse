"""Uma estação de artistas: o Last.fm quando a lista dele é de agora, senão o Deezer. Sem rede: os dois ``fetch`` são dublês."""

import asyncio
from types import SimpleNamespace

import pytest

from empiremuse.rules.radio_shuffle import Track
from empiremuse.utils.radio.artist_hits import ArtistHits
from empiremuse.utils.radio.deezer_feed import DeezerFeed, DeezerUnavailable
from empiremuse.utils.radio.lastfm_feed import LastFmFeed, LastFmUnavailable
from empiremuse.utils.radio.track_feed import FRESH_S, FeedUnavailable, TrackFeed
from tests.persistence.test_radio_store import FakeDb

pytestmark = pytest.mark.critical

OFF = {"error": 33}
UNKNOWN = {"error": 6}
QUOTA = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}


def people(*found):
    return {"data": [{"id": i, "name": n, "nb_fan": fans} for i, n, fans in found]}


def top(*songs):
    return {"data": [{"title": t, "rank": 900 - n, "artist": {"id": 1, "name": a}} for n, (a, t) in enumerate(songs)]}


def lastfm_top(*songs):
    return {"toptracks": {"track": [{"name": t, "artist": {"name": a}} for a, t in songs]}}


class World:
    """``lastfm`` e ``deezer``: a resposta (ou o erro) por artista perguntado e por caminho."""

    def __init__(self, *, key="KEY"):
        self.lastfm, self.deezer, self.asked, self.now = OFF, {}, [], 1_000_000.0
        pool = SimpleNamespace(database=FakeDb(), last_fm=SimpleNamespace(api_key=key) if key else None)
        clocks = {"clock": self.clock, "sleep": self.sleep, "monotonic": self.clock}
        self.artists = ArtistHits(
            LastFmFeed(pool, fetch=self.ask_lastfm, **clocks), DeezerFeed(pool, fetch=self.ask_deezer, clock=self.clock)
        )

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds

    async def ask_lastfm(self, params):
        self.asked.append("last.fm")
        return self._answer(self.lastfm)

    async def ask_deezer(self, path, params):
        path = f"search/{params['q']}" if path == "search/artist" else path
        self.asked.append(path)
        return self._answer(self.deezer[path])

    @staticmethod
    def _answer(answer):
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def world():
    w = World()
    w.deezer = {
        "search/joao gomes": people(
            (7, "Joao Gomes", 2_910), (1, "João Gomes", 2_974_798), (3, "Zé Vaqueiro", 9_000_000)
        ),
        "artist/1/top": top(
            ("João Gomes", "Dengo"), ("Raí Saia Rodada", "5 da Manhã"), ("João Gomes", "Dengo (Remix)")
        ),
    }
    return w


@pytest.mark.regression
@pytest.mark.asyncio
async def test_with_lastfm_off_the_station_plays_the_most_known_artist_of_that_name_from_deezer(world):
    """T-1144: com o Last.fm recusando tudo, a estação de artistas ficava sem músicas. As participações dele ficam."""
    result = await world.artists.artists_tracks(["joao gomes"])

    assert result.tracks == [Track("João Gomes", "Dengo"), Track("Raí Saia Rodada", "5 da Manhã")]
    assert result.complete is True and result.unknown == ()
    assert world.asked == ["last.fm", "search/joao gomes", "artist/1/top"]

    await world.artists.artists_tracks(["joao gomes"])
    assert len(world.asked) == 3  # tudo do cache


@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize("typed", ["Jorge e Mateus", "Henrique e Juliano", "Zé Neto e Cristiano"])
async def test_a_duo_typed_with_e_is_the_big_duo_and_not_a_namesake(world, typed):
    """T-1146: "e" e "&" não casavam: a dupla ficava desconhecida, ou tocava um homônimo de 35 mil fãs."""
    big = typed.replace(" e ", " & ")
    world.deezer |= {
        f"search/{typed}": people((1, big, 6_617_738), (2, typed, 35_073)),
        "artist/1/top": top((big, "Hit")),
    }

    result = await world.artists.artists_tracks([typed])

    assert result.tracks == [Track(big, "Hit")] and result.unknown == ()


@pytest.mark.asyncio
async def test_an_artist_without_songs_is_an_answer(world):
    world.deezer |= {"search/Mudo": people((5, "Mudo", 1)), "artist/5/top": {"data": []}}

    result = await world.artists.artists_tracks(["Mudo", "joao gomes"])

    assert result.complete is True and result.unknown == () and len(result.tracks) == 2


@pytest.mark.asyncio
async def test_it_plays_without_a_lastfm_key(world):
    keyless = World(key="")
    keyless.deezer = world.deezer

    assert len((await keyless.artists.artists_tracks(["joao gomes"])).tracks) == 2 and "last.fm" not in keyless.asked


@pytest.mark.asyncio
async def test_a_working_lastfm_answers_alone(world):
    world.lastfm = lastfm_top(("João Gomes", "Meu Pedaço de Pecado"))

    result = await world.artists.artists_tracks(["joao gomes"])

    assert [t.title for t in result.tracks] == ["Meu Pedaço de Pecado"] and world.asked == ["last.fm"]


@pytest.mark.asyncio
async def test_a_deezer_list_of_now_beats_an_old_one_of_lastfm_which_still_serves_when_both_are_out(world):
    world.lastfm = lastfm_top(("João Gomes", "Velha"))
    await world.artists.artists_tracks(["joao gomes"])
    world.now += FRESH_S + 1
    world.lastfm = OFF
    working, world.deezer = world.deezer, dict.fromkeys(world.deezer, QUOTA)

    old = await world.artists.artists_tracks(["joao gomes"])
    world.deezer = working
    new = await world.artists.artists_tracks(["joao gomes"])

    assert [t.title for t in old.tracks] == ["Velha"] and old.complete is False
    assert [t.title for t in new.tracks] == ["Dengo", "5 da Manhã"] and new.complete is True


@pytest.mark.asyncio
@pytest.mark.parametrize("lastfm", [OFF, UNKNOWN])
async def test_unknown_is_only_what_deezer_answered_it_does_not_have(world, lastfm):
    world.lastfm = lastfm
    world.deezer |= {"search/Xyzzy": people((9, "Xyz", 5)), "search/Fora": QUOTA}

    result = await world.artists.artists_tracks(["Xyzzy", "Fora", "joao gomes"])

    assert result.unknown == ("Xyzzy",) and result.complete is False and len(result.tracks) == 2

    world.now += FRESH_S + 1
    world.deezer = dict.fromkeys(world.deezer, QUOTA)
    assert (await world.artists.artists_tracks(["Xyzzy", "joao gomes"])).unknown == ()  # a resposta de ontem não vale


@pytest.mark.asyncio
async def test_an_old_name_with_a_list_of_now_is_not_complete(world):
    """A lista do artista é de agora (pedida pelo outro nome da dupla), mas o nome digitado veio da última resposta boa: tenta de novo em 10 min."""
    world.deezer |= {
        "search/Jorge e Mateus": people((1, "Jorge & Mateus", 6_617_738)),
        "search/Jorge & Mateus": people((1, "Jorge & Mateus", 6_617_738)),
        "artist/1/top": top(("Jorge & Mateus", "Hit")),
    }
    await world.artists.artists_tracks(["Jorge e Mateus"])
    world.now += FRESH_S + 1
    await world.artists.artists_tracks(["Jorge & Mateus"])
    world.deezer["search/Jorge e Mateus"] = QUOTA

    result = await world.artists.artists_tracks(["Jorge e Mateus"])

    assert result.tracks == [Track("Jorge & Mateus", "Hit")] and result.complete is False


@pytest.mark.asyncio
async def test_a_failure_reaches_who_was_already_waiting_and_the_next_request_tries_again():
    feed = TrackFeed(SimpleNamespace(database=FakeDb()))
    gate, calls = asyncio.Event(), []

    async def load():
        calls.append(1)
        await gate.wait()
        raise FeedUnavailable

    waiting = [asyncio.ensure_future(feed._rows("k", load)) for _ in range(2)]
    await asyncio.sleep(0)
    gate.set()
    results = await asyncio.gather(*waiting, return_exceptions=True)

    assert len(calls) == 1 and all(isinstance(r, FeedUnavailable) for r in results)
    with pytest.raises(FeedUnavailable):
        await feed._rows("k", load)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_nothing_from_any_source_is_unavailable(world):
    world.lastfm, world.deezer = LastFmUnavailable(), dict.fromkeys(world.deezer, DeezerUnavailable())
    with pytest.raises(DeezerUnavailable):
        await world.artists.artists_tracks(["joao gomes"])


@pytest.mark.asyncio
async def test_the_biggest_songs_of_each_artist_come_first_and_the_small_ones_stay_out(world):
    names = [f"A{n}" for n in range(10)]
    for place, name in enumerate(names, 100):
        world.deezer |= {
            f"search/{name}": people((place, name, 1)),
            f"artist/{place}/top": top(*((f"Convidado {n % 5} de {name}", f"{name} {n}") for n in range(40))),
        }

    tracks = (await world.artists.artists_tracks(names)).tracks

    assert {t.title for t in tracks[:10]} == {f"{name} 0" for name in names}
    assert (
        len(tracks) == 100 and max(int(t.title.split()[1]) for t in tracks) == 9
    )  # 10 de cada, também nas participações
