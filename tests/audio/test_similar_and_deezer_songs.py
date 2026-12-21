"""De uma música para as parecidas (Last.fm) e de um nome para a música (Deezer): memória, descanso, a gravação certa e nada de nomes no log.
Sem rede nem relógio de verdade: a leitura é um dublê."""

import asyncio
import logging
from types import SimpleNamespace

import aiohttp
import pytest

from empiremuse.rules.group_taste import Similar
from empiremuse.rules.radio_shuffle import Track
from empiremuse.utils.music.deezer_song import REST_S, DeezerDown, DeezerSongs
from empiremuse.utils.music.similar_songs import EMPTY_FOR_S, FAILED_FOR_S, KNOWN_FOR_S, SimilarSongs
from empiremuse.utils.radio.lastfm_feed import LastFmBusy, LastFmUnavailable
from empiremuse.utils.turns import Turn

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

SONG = Track("Djavan", "Oceano")
ROWS = [Similar(Track("Marisa Monte", "Ainda Bem"), 1.0, 900)]


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


# ---------------------------------------------------------------------- parecidas


def similar_songs(*answers):
    clock, asked = Clock(), []

    async def similar_tracks(song, turn, wait_s):
        asked.append(song)
        await asyncio.sleep(0)
        answer = answers[min(len(asked), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    feed = SimpleNamespace(configured=True, similar_tracks=similar_tracks)
    return SimilarSongs(feed, clock=clock), clock, asked


def read(songs, song=SONG):
    return songs.read(song, Turn.AUTOPLAY, 5)


async def test_players_that_ask_together_make_one_read_and_the_accents_do_not_matter():
    songs, _, asked = similar_songs(ROWS)

    found = await asyncio.gather(read(songs), read(songs), read(songs, Track("DJAVAN", "Océano")))

    assert found == [ROWS] * 3 and len(asked) == 1 and songs.known(SONG) == ROWS


@pytest.mark.parametrize(("answer", "kept_for"), [(ROWS, KNOWN_FOR_S), ([], EMPTY_FOR_S)])
async def test_a_list_is_kept_a_day_and_an_unknown_song_six_hours(answer, kept_for):
    songs, clock, asked = similar_songs(answer)
    await read(songs)
    clock.now += kept_for - 1
    await read(songs)
    assert len(asked) == 1

    clock.now += 2
    await read(songs)
    assert len(asked) == 2


async def test_a_failure_rests_a_minute_and_a_turn_that_did_not_come_does_not():
    songs, clock, asked = similar_songs(LastFmBusy(), LastFmUnavailable(), ROWS)
    for asked_times in (1, 2, 2):
        with pytest.raises(LastFmUnavailable):
            await read(songs)
        assert len(asked) == asked_times and songs.known(SONG) == []

    clock.now += FAILED_FOR_S + 1
    assert await read(songs) == ROWS


# ---------------------------------------------------------------------- do nome para a música


def row(title="Oceano", artist="Djavan", **more):
    fields = {"id": 7, "title": title, "duration": 240, "isrc": "BRXXX8900001", "artist": {"id": 14687, "name": artist}}
    return {**fields, "album": {"cover_big": "https://cdn-images.dzcdn.net/images/cover/x/500x500.jpg"}, **more}


def deezer_songs(*answers):
    clock, asked = Clock(), []

    async def request(path, params):
        asked.append((path, params))
        answer = answers[min(len(asked), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return DeezerSongs(request, clock=clock, sleep=clock.sleep), clock, asked


def find(songs, song=SONG):
    return songs.find(song, Turn.AUTOPLAY, 5)


async def test_the_same_recording_is_found_among_the_results_and_remembered():
    songs, _, asked = deezer_songs({"data": ["x", row("Oceano (Ao Vivo)", id=1), row(artist="Karaokê", id=2), row()]})

    found = await find(songs)
    await find(songs)
    assert await find(songs, Track("Djavan", 'Oce"ano')) == found  # a pontuação não faz outra música

    assert (found.id, found.duration_ms, found.isrc) == ("7", 240_000, "BRXXX8900001")
    assert found.link == "https://www.deezer.com/track/7" and found.cover.startswith("https://cdn-images.dzcdn.net/")
    assert [params["q"] for _, params in asked] == [
        'artist:"Djavan" track:"Oceano"',
        'artist:"Djavan" track:"Oce ano"',  # a aspa do nome fecharia o campo
    ]


def refused(status):
    return aiohttp.ClientResponseError(SimpleNamespace(real_url="https://x/?q=Djavan"), (), status=status)


@pytest.mark.parametrize(
    "error",
    [
        {"error": {"code": 4, "message": "Quota limit exceeded Djavan"}},
        aiohttp.ClientConnectionError("Djavan"),
        TimeoutError(),
        refused(503),
    ],
)
async def test_deezer_down_rests_a_minute_and_the_log_has_no_names(error, caplog):
    songs, clock, asked = deezer_songs(error, {"data": [row()]})
    with caplog.at_level(logging.DEBUG):
        for _ in range(2):
            with pytest.raises(DeezerDown):
                await find(songs)
    assert len(asked) == 1 and "Djavan" not in caplog.text

    clock.now += REST_S + 1
    assert (await find(songs)).id == "7"  # o erro não ficou guardado


async def test_an_error_about_one_search_does_not_stop_the_others():
    songs, _, asked = deezer_songs({"error": {"code": 800}}, {"data": [row()]})
    with pytest.raises(DeezerDown):
        await find(songs)

    assert (await find(songs)).id == "7" and len(asked) == 2


async def test_four_searches_at_a_time_and_who_waits_sees_the_rest():
    gate, open_now, most, asked = asyncio.Event(), 0, 0, 0

    async def request(path, params):
        nonlocal open_now, most, asked
        asked += 1
        open_now += 1
        most = max(most, open_now)
        await gate.wait()
        open_now -= 1
        raise aiohttp.ClientConnectionError

    clock = Clock()
    songs = DeezerSongs(request, clock=clock, sleep=clock.sleep)
    waiting = [asyncio.ensure_future(find(songs, Track("Djavan", f"Música {n}"))) for n in range(5)]
    for _ in range(5):
        await asyncio.sleep(0)
    gate.set()
    failed = await asyncio.gather(*waiting, return_exceptions=True)

    assert most == asked == 4  # a quinta não pergunta: a falha das outras abriu o descanso
    assert [type(each) for each in failed] == [DeezerDown] * 5
