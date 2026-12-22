"""De uma música para as parecidas (Last.fm, depois Deezer) e de um nome para a música (Deezer): memória, a gravação certa e o id do artista.
Sem rede nem relógio de verdade: as leituras são dublês. A taxa e o descanso são de ``tests/utils/test_deezer_gate.py``."""

import asyncio
from types import SimpleNamespace

import pytest

from empiremuse.rules.group_taste import DEEZER_UNHEARD, LASTFM_UNHEARD, Similar
from empiremuse.rules.radio_shuffle import Track
from empiremuse.utils.deezer_gate import DeezerBusy, DeezerDown
from empiremuse.utils.music.deezer_song import DeezerSongs
from empiremuse.utils.music.similar_songs import (
    EMPTY_FOR_S,
    FAILED_FOR_S,
    KNOWN_FOR_S,
    SimilarSongs,
    SimilarUnavailable,
)
from empiremuse.utils.radio.lastfm_feed import LastFmBusy, LastFmMissing, LastFmUnavailable
from empiremuse.utils.turns import Turn

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

SONG = Track("Djavan", "Oceano")
ROWS = [Similar(Track("Marisa Monte", "Ainda Bem"), 1.0, 900)]
COVER = {"cover_big": "https://cdn-images.dzcdn.net/images/cover/x/500x500.jpg"}


def row(title="Oceano", artist="Djavan", artist_id=14687, **more):
    fields = {"id": 7, "title": title, "duration": 240, "isrc": "BRXXX8900001", "album": COVER}
    return {**fields, "artist": {"id": artist_id, "name": artist}, **more}


def page(*rows):
    return {"data": list(rows)}


class Sources:
    """O Last.fm e o Deezer: uma resposta (ou erro) para cada pergunta, ou uma lista delas, em ordem."""

    def __init__(self, lastfm=LastFmMissing(), **deezer):
        self.now, self.asked, self.queries = 1000.0, [], []
        self.answers = {"last.fm": lastfm, **{path.replace("_", "/"): answer for path, answer in deezer.items()}}
        clock = {"clock": lambda: self.now}
        self.deezer = DeezerSongs(SimpleNamespace(ask=self._ask_deezer), **clock)
        self.similar = SimilarSongs(SimpleNamespace(similar_tracks=self._ask_lastfm), self.deezer, **clock)

    async def _answer(self, name):
        self.asked.append(name)
        await asyncio.sleep(0)
        answer = self.answers[name]
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def _ask_lastfm(self, song, turn, wait_s):
        return await self._answer("last.fm")

    async def _ask_deezer(self, path, params, turn, wait_s):
        self.queries.append(params.get("q"))
        return await self._answer(path)

    async def read(self, song=SONG):
        return await self.similar.read(song, Turn.AUTOPLAY, 5)

    async def find(self, song=SONG):
        return await self.deezer.find(song, Turn.AUTOPLAY, 5)


# ---------------------------------------------------------------------- parecidas


async def test_players_that_ask_together_make_one_read_and_the_accents_do_not_matter():
    sources = Sources([ROWS])

    found = await asyncio.gather(sources.read(), sources.read(), sources.read(Track("DJAVAN", "Océano")))

    assert [each.songs for each in found] == [ROWS] * 3 and sources.asked == ["last.fm"]
    assert sources.similar.known(SONG) == found[0] and found[0].unheard == LASTFM_UNHEARD


@pytest.mark.parametrize(
    "lastfm", [LastFmMissing(), LastFmUnavailable(), LastFmBusy(), [[]]], ids=lambda x: str(type(x))
)
async def test_what_lastfm_does_not_give_comes_from_the_radio_of_the_artist(lastfm):
    radio = page(
        row("Sina", rank=500), row("Sina (Karaokê)", rank=900), row("Ainda Bem", "Marisa Monte", 9, id=8, rank=800)
    )
    sources = Sources(lastfm, search=page(row()), artist_14687_radio=radio)

    found = await sources.read()

    assert [(each.song.title, each.match, each.plays) for each in found.songs] == [
        ("Sina", 1, 500),
        ("Ainda Bem", 0.5, 800),
    ]
    assert found.unheard == DEEZER_UNHEARD and sources.similar.known(SONG) == found
    sources.asked.clear()
    assert await sources.read(Track("Djavan", "Sina")) == found  # a lista é do artista
    assert (await sources.find(Track("Marisa Monte", "Ainda Bem"))).id == "8"  # a escolhida já está na memória
    assert sources.asked in ([], ["last.fm"])


async def test_each_answer_is_kept_for_its_time():
    for answer, kept_for in [(page(row()), KNOWN_FOR_S), (page(), EMPTY_FOR_S), (DeezerDown(), FAILED_FOR_S)]:
        sources = Sources(artist_1_radio=answer)

        async def reads():
            sources.deezer.know_artist("Djavan", 1)
            await asyncio.gather(sources.read(), return_exceptions=True)
            return sources.asked.count("artist/1/radio")

        assert await reads() == 1
        sources.now += kept_for - 1
        assert await reads() == 1
        sources.now += 2
        assert await reads() == 2


@pytest.mark.regression
async def test_a_read_that_started_before_the_hardreset_is_not_kept():
    """PR 324 (CodeRabbit): a resposta que chegava depois do ``hardreset`` voltava para a memória por 24 h."""
    sources = Sources([ROWS])
    reading = asyncio.ensure_future(sources.read())
    await asyncio.sleep(0)  # a leitura já espera o Last.fm
    assert sources.asked == ["last.fm"]
    sources.similar.forget_all()

    assert (await reading).songs == ROWS
    assert sources.similar.known(SONG).songs == ()


async def test_only_when_no_source_answered_it_is_unavailable_and_a_turn_that_did_not_come_is_not_a_failure():
    sources = Sources(artist_1_radio=DeezerBusy())
    sources.deezer.know_artist("Djavan", 1)
    for _ in range(2):
        with pytest.raises(SimilarUnavailable):
            await sources.read()
    assert sources.asked.count("artist/1/radio") == 2

    nobody = Sources(search=page(), search_artist=page())
    assert (await nobody.read()).songs == ()


@pytest.mark.regression
@pytest.mark.parametrize("stuck", ["last.fm", "search", "search/artist", "artist/1/radio"])
async def test_a_screen_that_waits_for_its_turn_does_not_hold_the_autoplay(stuck):
    """T-1126: "Parecidas" esperava a vez até 10 s com a trava da música, e o autoplay da mesma música esperou 14,9 s em vez de 5 s."""
    sources = Sources(
        [[]], search=page(), search_artist=page(person(1, "Djavan", 9)), artist_1_radio=page(row("Sina", artist_id=1))
    )
    answer, turn_came = sources._answer, asyncio.Event()

    async def waits_first(name):
        if name == stuck and name not in sources.asked:
            sources.asked.append(name)
            await turn_came.wait()
        return await answer(name)

    sources._answer = waits_first
    screen = asyncio.create_task(sources.similar.read(SONG, Turn.SIMILAR, 5))
    while stuck not in sources.asked:
        await asyncio.sleep(0)

    async with asyncio.timeout(1):
        found = await sources.read()
    assert len(found.songs) == 1 and not screen.done()

    turn_came.set()
    assert await screen == found


# ---------------------------------------------------------------------- do nome para a música e o artista


async def test_the_same_recording_is_found_among_the_results_and_remembered():
    results = page("x", row("Oceano (Ao Vivo)", id=1), row(artist="Karaokê", id=2), row())
    sources = Sources(search=results)

    found = await sources.find()
    await sources.find()
    assert await sources.find(Track("Djavan", 'Oce"ano')) == found  # a pontuação não faz outra música

    assert (found.id, found.duration_ms, found.isrc) == ("7", 240_000, "BRXXX8900001")
    assert found.link == "https://www.deezer.com/track/7" and found.cover.startswith("https://cdn-images.dzcdn.net/")
    assert sources.queries == ["Djavan Oceano", "Djavan Oce ano"]


async def test_no_name_becomes_a_field_of_the_search_and_a_title_of_another_artist_is_not_the_song():
    sources = Sources(search=page(row("Oceano", "Outro", 5)))

    assert await sources.find(Track('artist:"Djavan"', "track:\x00Oceano")) is None
    assert sources.queries == ["artist Djavan track Oceano"]


def person(artist_id, name, fans):
    return {"id": artist_id, "name": name, "nb_fan": fans}


@pytest.mark.parametrize(
    ("search", "people", "artist_id", "calls"),
    [
        (page(row()), None, 14687, ["search"]),
        (page(row("Outra", "Alguém", 3), row("Oceano (Ao Vivo)")), None, 14687, ["search"]),  # "Infiel" só existe ao vivo
        (page(), page(person(2, "Djavan", 10), person(1, "DJAVAN", 900), person(3, "Djavan Jr", 9999)), 1, ["search", "search/artist"]),
        (page(), page(person(3, "Djavan Jr", 9999)), None, ["search", "search/artist"]),
    ],
    ids=["the_song", "only_live", "same_name_twice", "no_artist"],
)  # fmt: skip
async def test_the_artist_of_a_song(search, people, artist_id, calls):
    sources = Sources(search=search, search_artist=people)

    for _ in range(2):
        assert await sources.deezer.artist_of(SONG, Turn.AUTOPLAY, 5) == artist_id
    assert sources.asked == calls


async def test_a_song_that_came_from_deezer_brings_the_artist():
    sources = Sources()
    sources.deezer.know_artist("Djavan", 14687)

    assert await sources.deezer.artist_of(SONG, Turn.AUTOPLAY, 5) == 14687 and sources.asked == []


async def test_an_error_is_not_remembered_as_an_answer():
    sources = Sources(search=[DeezerDown(), page(row())])
    with pytest.raises(DeezerDown):
        await sources.find()

    assert sources.deezer.known(SONG) is None and (await sources.find()).id == "7"


@pytest.mark.regression
@pytest.mark.parametrize("lookup", ["song", "list"])
async def test_follower_has_its_own_budget_while_the_original_read_finishes(lookup):
    sources = Sources([ROWS], search=page(row()))
    entered, release = asyncio.Event(), asyncio.Event()
    answer = sources._answer

    async def held(name):
        if lookup == "list" and name != "last.fm":
            raise DeezerBusy
        entered.set()
        await release.wait()
        return await answer(name)

    sources._answer = held
    read = sources.deezer.find if lookup == "song" else sources.similar.read
    leader = asyncio.create_task(read(SONG, Turn.AUTOPLAY, 5))
    await entered.wait()
    follower = asyncio.create_task(read(SONG, Turn.AUTOPLAY, 0))
    for _ in range(10):
        await asyncio.sleep(0)
    try:
        assert follower.done() and not leader.done()
    finally:
        release.set()
        await asyncio.gather(leader, follower, return_exceptions=True)
    assert isinstance(follower.exception(), DeezerBusy if lookup == "song" else SimilarUnavailable)
    assert leader.result()
