"""As listas do Last.fm da rádio personalizada (item 8, R5): balde de 1 req/s com rajada 3, cache de 24 h com a velha servindo até 7 d, artista desconhecido
sem erro e nada de chave nem URL no log. Sem rede: o ``fetch`` é um dublê."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from empiremuse.utils.radio import track_feed
from empiremuse.utils.radio.lastfm_feed import (
    ARTIST_LIMIT,
    OFF_S,
    LastFmFeed,
    LastFmMissing,
    LastFmUnavailable,
)
from empiremuse.utils.radio.track_feed import BURST, FRESH_S, STALE_S
from tests.persistence.test_radio_store import FakeDb

pytestmark = pytest.mark.critical


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


def artist_page(*pairs):
    return {"toptracks": {"track": [{"name": t, "artist": {"name": a}} for a, t in pairs]}}


def make(fetch, *, key="SECRETKEY"):
    clock = Clock()
    pool = SimpleNamespace(database=FakeDb(), last_fm=SimpleNamespace(api_key=key) if key else None)
    feed = LastFmFeed(pool, fetch=fetch, clock=clock, sleep=clock.sleep, monotonic=clock)
    return SimpleNamespace(feed=feed, clock=clock, pool=pool)


class Calls:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    async def __call__(self, params):
        self.calls.append(dict(params))
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return response


async def titles(w, artist):
    return [hit.title for hit in (await w.feed.artist_hits(artist))[0]]


class TestArtist:
    @pytest.mark.asyncio
    async def test_hostile_text_and_malformed_items_are_dropped(self):
        bad = {
            "toptracks": {
                "track": [
                    {"name": "ok", "artist": {"name": "A\u202eB"}},
                    {"name": 5},
                    "x",
                    {"name": "t" * 101, "artist": {"name": "A"}},
                    {"name": "good", "artist": {"name": "Z"}},
                ]
            }
        }

        assert await titles(make(Calls(bad)), "Z") == ["good"]

    @pytest.mark.asyncio
    async def test_an_unknown_artist_is_an_empty_list_marked_unknown_not_an_error(self):
        w = make(Calls({"error": 6, "message": "The artist you supplied could not be found"}))

        hits, listed = await w.feed.artist_hits("Xyzzy")
        assert hits == [] and listed.unknown is True

    @pytest.mark.asyncio
    async def test_the_artist_request_autocorrects_the_name(self):
        calls = Calls(artist_page(("Djavan", "Oceano")))
        w = make(calls)

        await w.feed.artist_hits("djavan")

        assert calls.calls[0]["limit"] == str(ARTIST_LIMIT) and calls.calls[0]["autocorrect"] == "1"


class TestCache:
    @pytest.mark.asyncio
    async def test_a_fresh_list_is_not_fetched_again(self):
        calls = Calls(artist_page(("A", "1")))
        w = make(calls)
        await w.feed.artist_hits("A")

        await w.feed.artist_hits("a")  # a mesma chave normalizada

        assert len(calls.calls) == 1

    @pytest.mark.asyncio
    async def test_after_24_hours_it_is_fetched_again(self):
        calls = Calls(artist_page(("A", "1")), artist_page(("A", "2")))
        w = make(calls)
        await w.feed.artist_hits("A")
        w.clock.now += FRESH_S + 1

        assert await titles(w, "A") == ["2"]

    @pytest.mark.asyncio
    async def test_when_lastfm_fails_the_old_list_serves_up_to_7_days_and_not_beyond(self):
        calls = Calls(artist_page(("A", "1")), LastFmUnavailable())
        w = make(calls)
        await w.feed.artist_hits("A")
        w.clock.now += FRESH_S + 1

        assert await titles(w, "A") == ["1"]

        w.clock.now += STALE_S
        with pytest.raises(LastFmUnavailable):
            await w.feed.artist_hits("A")

    @pytest.mark.regression
    @pytest.mark.asyncio
    @pytest.mark.parametrize("empty", [{}, {"toptracks": None}, {"toptracks": "x"}])
    async def test_an_answer_without_the_list_does_not_replace_the_good_one(self, empty):
        """T-1108: um 200 sem ``toptracks`` virava "artista sem músicas" por 24 h."""
        w = make(Calls(artist_page(("A", "1")), empty))
        await w.feed.artist_hits("A")
        w.clock.now += FRESH_S + 1

        assert await titles(w, "A") == ["1"]


class TestRate:
    @pytest.mark.asyncio
    async def test_fifty_cold_artists_never_exceed_one_request_per_second_after_the_burst(self):
        calls = Calls(artist_page(("A", "1")))
        w = make(calls)
        start = w.clock.now

        for number in range(50):
            await w.feed.artist_hits(f"Artista {number}")

        elapsed = w.clock.now - start
        assert len(calls.calls) == 50 and elapsed >= 50 - BURST - 1

    @pytest.mark.asyncio
    async def test_a_response_with_an_error_code_is_unavailable_and_logs_no_key(self, caplog):
        w = make(Calls({"error": 29, "message": "Rate Limit Exceeded SECRETKEY"}))

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(LastFmUnavailable):
                await w.feed.artist_hits("A")

        assert "SECRETKEY" not in caplog.text


class _Response:
    """Uma resposta HTTP 200 com o corpo dado, em pedaços."""

    status = 200

    def __init__(self, *chunks):
        self.chunks, self.read = chunks, 0
        self.content = SimpleNamespace(iter_chunked=self._chunks)

    async def _chunks(self, size):
        for chunk in self.chunks:
            self.read += 1
            yield chunk

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _serve(monkeypatch, response):
    class Session:
        def __init__(self, **kwargs):
            pass

        def get(self, *args, **kwargs):
            return response

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(track_feed.aiohttp, "ClientSession", Session)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_too_deeply_nested_body_is_unavailable_not_a_crash(monkeypatch):
    """PI 72: ``json.loads`` estoura a recursão com ``[`` × 100 000; a falha é "Last.fm fora", nunca ``RecursionError`` subindo."""
    _serve(monkeypatch, _Response(b"[" * 100_000))
    w = make(Calls({}))

    with pytest.raises(LastFmUnavailable):
        await w.feed._http_json({"method": "artist.gettoptracks"})


@pytest.mark.asyncio
async def test_a_body_over_the_limit_is_refused_without_reading_the_rest(monkeypatch):
    response = _Response(b'{"a": "', b"x" * track_feed.MAX_BODY, b'"}', b" ")
    _serve(monkeypatch, response)

    with pytest.raises(LastFmUnavailable):
        await make(Calls({})).feed._http_json({"method": "artist.gettoptracks"})

    assert response.read == 2


class TestOff:
    @pytest.mark.regression
    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", [33, 10, 26])
    async def test_a_refused_account_is_asked_once_and_again_only_after_six_hours(self, code):
        """T-1144: desde 2026-12-01 toda leitura volta com o erro 33."""
        calls = Calls({"error": code}, artist_page(("B", "Hit")))
        w = make(calls)
        start = w.clock.now
        for artist in "ABCDEFGH":
            with pytest.raises(LastFmUnavailable):
                await w.feed.artist_hits(artist)
        w.clock.now += OFF_S - 1
        with pytest.raises(LastFmUnavailable):
            await w.feed.artist_hits("B")
        assert len(calls.calls) == 1 and w.clock.now == start + OFF_S - 1  # nem a vez no balde foi gasta

        w.clock.now += 1

        assert await titles(w, "B") == ["Hit"]
        await w.feed.artist_hits("C")
        assert len(calls.calls) == 3  # ligado de novo

    @pytest.mark.asyncio
    async def test_the_test_question_that_fails_leaves_it_off_for_six_hours_more(self):
        calls = Calls({"error": 33})
        w = make(calls)
        for _ in range(2):
            with pytest.raises(LastFmUnavailable):
                await w.feed.artist_hits("A")
            w.clock.now += OFF_S
        w.clock.now -= 1
        with pytest.raises(LastFmUnavailable):
            await w.feed.artist_hits("A")

        assert len(calls.calls) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "before", [[artist_page()] * int(BURST), [{"error": 33}]], ids=["waiting", "test question"]
    )
    async def test_who_waits_while_the_account_is_refused_does_not_ask_too(self, before):
        class Slow(Calls):
            async def __call__(self, params):
                await asyncio.sleep(0)
                return await super().__call__(params)

        async def sleep(seconds):
            w.clock.now += seconds
            await asyncio.sleep(0)

        calls = Slow(*before, {"error": 33})
        w = make(calls)
        w.feed._sleep = sleep
        for number in range(len(before)):
            await asyncio.gather(w.feed.artist_hits(f"antes {number}"), return_exceptions=True)
        w.clock.now += OFF_S if len(before) == 1 else 0

        await asyncio.gather(w.feed.artist_hits("A"), w.feed.artist_hits("B"), return_exceptions=True)

        assert len(calls.calls) == len(before) + 1

    @pytest.mark.asyncio
    async def test_without_a_key_nothing_is_asked(self):
        calls = Calls(artist_page())

        with pytest.raises(LastFmMissing):
            await make(calls, key="").feed.artist_hits("A")

        assert calls.calls == []
