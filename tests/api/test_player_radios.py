"""``GET /player/radios`` e os ids ``rb:<uuid>`` do ``radio_play``: quem vê qual servidor, o que sai e o que o app não pode pedir."""

import asyncio
import io
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from empiremuse.panel.member_authz import MemberAccessDenied
from empiremuse.rules.radio_stations import Station
from empiremuse.utils.radio import RadioHub, directory as directory_module
from empiremuse.utils.radio.directory import POPULAR_LIMIT, SHELF_CACHE_SIZE, SHELF_TTL_S, Directory
from empiremuse.utils.radio.favorites import FavoriteStation
from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused
from empiremuse.utils.radio.logo import LogoResult
from empiremuse.utils.url_guard import ensure_public_url
from empiremuse.rules.radio_mode import Decision
from tests.api.support import ApiTestCase, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, load_spec
from tests.support.live_world import LiveWorld

pytestmark = pytest.mark.critical

ME, OTHER = 1001, 2002
CHECKER = SpecChecker(load_spec())


def uid(n):
    return f"96062a7b-0601-11e8-ae97-{n:012d}"


def entry(n, **fields):
    return {
        "stationuuid": uid(n),
        "name": f"Radio {n}",
        "url_resolved": f"https://stream.example.com/{n}",
        "codec": "MP3",
        "bitrate": 128,
        "hls": 0,
        "country": "Brazil",
        "state": "Bahia",
        "tags": "pop,rock",
        "favicon": "https://img.example.com/logo.png",
        **fields,
    }


class Upstream:
    """O Radio Browser de mentira, com os pedidos vistos."""

    def __init__(self):
        self.calls = []
        self.payload = [entry(n) for n in range(1, 21)]

    async def __call__(self, mirror, path, query):
        self.calls.append((path, query))
        if "uuids" in query:
            return [e for e in self.payload if e["stationuuid"] in query["uuids"].split(",")]
        return self.payload


def make_directory(upstream, clock=lambda: 0.0):
    async def mirrors():
        return ["de1.api.radio-browser.info"]

    bucket = NS(try_acquire=lambda reserve=0.0: True)
    return Directory(fetcher=upstream, mirrors=mirrors, bucket=bucket, clock=clock)


class RadiosCase(ApiTestCase):
    def make_pool(self):
        self.world = LiveWorld((ME, OTHER), dj_role={ME})
        pool = self.world.pool
        pool.bots, pool.database = [], None
        self.upstream = Upstream()
        self.favorites = [FavoriteStation(uid(1), "Radio do server")]
        self.stars = [FavoriteStation(uid(30), "Minha")]
        self.decision = AsyncMock(return_value=Decision.DIRECT)
        pool.radio = NS(
            directory=make_directory(self.upstream),
            favorites=NS(list=AsyncMock(side_effect=lambda gid: self.favorites)),
            user_favorites=NS(stations=AsyncMock(side_effect=lambda user: self.stars)),
            health=NS(unavailable=lambda uuid: uuid == uid(2)),
            jukebox=NS(live_access=self.decision),
        )
        return pool

    def setUp(self):
        super().setUp()
        self.mine = self.new_session()

    def ask(self, query="", session=None):
        response = self.api("GET", f"/player/radios{query}", session=session or self.mine)
        CHECKER.check("GET", "/api/v1/player/radios", response)
        return response

    def leave_call(self):
        self.pool.get_all_bots = lambda: []


class ShelfTest(RadiosCase):
    def test_favorites_first_then_popular_up_to_twelve(self):
        body = body_of(self.ask())

        live = body["live"]
        assert len(live) == 12 and body["play"] == "yes" and body["reason"] is None
        assert [(i["id"], i["origin"], i["starred"]) for i in live[:3]] == [
            (uid(1), "server", False),
            (uid(30), "mine", True),
            (f"rb:{uid(3)}", "popular", False),
        ]
        assert live[2]["genre"] == "pop" and live[2]["place"] == "Bahia"
        assert live[2]["logo"] == f"/api/v1/player/covers/s/{uid(3)}"
        assert "stream.example.com" not in str(body) and "img.example.com" not in str(body)

    def test_the_directory_is_asked_once(self):
        self.ask()
        asked = len(self.upstream.calls)
        self.ask()

        assert len(self.upstream.calls) == asked == 2  # as favoritas numa só e as em alta noutra

    def test_play_follows_the_radio_rules(self):
        self.decision.return_value = Decision.VOTE
        assert body_of(self.ask())["play"] == "vote"

        self.decision.side_effect = RadioRefused("jukebox.radio.dj_only")
        body = body_of(self.ask())
        assert (body["play"], body["reason"]) == ("no", "not_dj")

    def test_without_a_call_play_is_locked(self):
        self.leave_call()

        body = body_of(self.ask())

        assert (body["play"], body["reason"]) == ("no", "not_in_voice")
        assert self.favorites[0].uuid not in [i["id"] for i in body["live"]]  # sem servidor, nada de favorita dele


class AccessTest(RadiosCase):
    def test_no_session_is_401(self):
        response = self.api("GET", "/player/radios", session="x" * 40)

        assert response.code == 401

    def test_guild_id_needs_membership(self):
        self.leave_call()
        self.ctx.member_authorizer.authorize = AsyncMock(side_effect=MemberAccessDenied)

        response = self.ask("?guild_id=999")

        assert response.code == 404
        self.pool.radio.favorites.list.assert_not_awaited()

    def test_a_member_sees_the_guild_asked_for(self):
        self.leave_call()
        self.ctx.member_authorizer.authorize = AsyncMock()

        body = body_of(self.ask("?guild_id=77"))

        assert body["live"][0]["origin"] == "server"
        self.pool.radio.favorites.list.assert_awaited_once_with(77)

    def test_the_call_wins_over_the_guild_asked_for(self):
        self.ask("?guild_id=999")

        self.pool.radio.favorites.list.assert_awaited_once_with(self.world.guild.id)

    def test_activity_session_only_sees_its_own_guild(self):
        session = self.new_activity_session(guild_id=self.world.guild.id)

        assert body_of(self.ask(session=session))["play"] == "yes"
        assert self.ask("?guild_id=999", session).code == 404

    def test_bad_guild_id(self):
        assert error_code(self.ask("?guild_id=abc")) == "validation_failed"


class LogoTest(RadiosCase):
    def test_station_logo_goes_through_the_cover_route(self):
        png = io.BytesIO()
        Image.new("RGBA", (4, 4)).save(png, "PNG")
        self.pool.radio.directory.logo_png = AsyncMock(return_value=LogoResult(png.getvalue()))

        response = self.api("GET", f"/player/covers/s/{uid(3)}?s=96", session=self.mine)

        assert response.code == 200 and response.headers["Content-Type"] == "image/webp"
        assert self.api("GET", "/player/covers/s/nope?s=96", session=self.mine).code == 404


class PlayTest(RadiosCase):
    def setUp(self):
        super().setUp()
        self.played = []
        station = Station(uid(3), "Radio 3", "https://stream.example.com/3", "MP3", 128, "Brazil")

        async def play_live(member, player, uuid):
            self.played.append(uuid)
            return "jukebox.radio.started", {}

        self.pool.radio.jukebox = NS(
            check_live=AsyncMock(), find_station=AsyncMock(return_value=station), play_live=play_live
        )
        self.world.service.pool = self.pool
        self.pool.player_control = self.world.service

    def play(self, station):
        return self.api("POST", "/player/actions", session=self.mine, body={"op": "radio_play", "station": station})

    def test_popular_id_plays_by_its_uuid(self):
        response = self.play(f"rb:{uid(3)}")

        assert response.code == 200, response.body
        assert self.played == [uid(3)]

    def test_an_address_or_unknown_prefix_is_not_an_id(self):
        for station in ("https://stream.example.com/3", f"jukebox:{uid(3)}", "rb:", f"rb:rb:{uid(3)}"):
            assert self.play(station).code == 400, station
        assert not self.played


@pytest.mark.asyncio
async def test_popular_cache_is_bounded_and_expires():
    upstream, now = Upstream(), [0.0]
    directory = make_directory(upstream, clock=lambda: now[0])
    upstream.payload = [entry(n) for n in range(1, POPULAR_LIMIT + 20)]

    assert len(await directory.popular("BR")) <= POPULAR_LIMIT
    for n in range(SHELF_CACHE_SIZE + 5):
        await directory.popular(f"{chr(65 + n // 26)}{chr(65 + n % 26)}")
    assert len(directory._popular) <= SHELF_CACHE_SIZE
    asked = len(upstream.calls)
    now[0] = SHELF_TTL_S + 1
    await directory.popular("BR")
    assert len(upstream.calls) == asked + 1


@pytest.mark.asyncio
async def test_a_directory_failure_is_not_retried_at_once():
    upstream = Upstream()
    upstream.payload = None
    directory = make_directory(upstream)

    assert await directory.popular("BR") == () and await directory.popular("BR") == ()
    assert len(upstream.calls) == 1


class Gated(Upstream):
    """Segura as leituras de um país até ``release``."""

    def __init__(self, held):
        super().__init__()
        self.held, self.release = held, asyncio.Event()

    async def __call__(self, mirror, path, query):
        if query.get("countrycode") == self.held:
            self.calls.append((path, query))
            await self.release.wait()
            return self.payload
        return await super().__call__(mirror, path, query)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_slow_country_stalls_neither_the_cache_nor_other_countries():
    upstream = Gated("AR")
    directory = make_directory(upstream)
    cached = await directory.popular("BR")
    slow = [asyncio.create_task(directory.popular("AR")) for _ in range(2)]
    while not any(q.get("countrycode") == "AR" for _, q in upstream.calls):
        await asyncio.sleep(0)

    assert await directory.popular("BR") == cached and await directory.popular("PT")
    upstream.release.set()
    first, second = await asyncio.gather(*slow)
    assert first == second and first
    assert sum(q.get("countrycode") == "AR" for _, q in upstream.calls) == 1


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_wait_for_a_read_is_bounded_and_the_read_still_fills_the_cache(monkeypatch):
    monkeypatch.setattr(directory_module, "POPULAR_WAIT_S", 0)
    upstream = Gated("BR")
    directory = make_directory(upstream)

    assert await directory.popular("BR") == ()
    reading = directory._popular_reads["BR"]
    upstream.release.set()
    await reading
    assert await directory.popular("BR") and len(upstream.calls) == 1


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_address_that_plays_is_the_one_guarded():
    class Redirecting(Upstream):
        async def __call__(self, mirror, path, query):
            if path.startswith("/json/url/"):
                return {"ok": True, "url": "http://10.0.0.1/interno"}
            return await super().__call__(mirror, path, query)

    directory = make_directory(Redirecting())
    directory.stream_guard = ensure_public_url  # o IP literal é recusado sem DNS

    assert await directory.fresh_for_play(uid(3)) is None


def test_the_hub_directory_guards_the_streams():
    assert RadioHub(MagicMock()).directory.stream_guard is ensure_public_url


@pytest.mark.regression
@pytest.mark.asyncio
async def test_every_favorite_asked_for_in_a_batch_comes_back():
    upstream = Upstream()
    upstream.payload = [entry(n) for n in range(1, 31)]

    assert len(await make_directory(upstream).details([uid(n) for n in range(1, 31)])) == 30
