"""O perfil público do Spotify e o link curto (Alto): páginas montadas à mão, servidor local e relógio falso; nunca o site de verdade.

Prova as três respostas (``listed``, ``empty``, ``unavailable``), que só entra o que a página diz do perfil pedido e com formato
conferido, os limites de pedidos e que o bot só se conecta ao host e aos endereços conferidos.
"""

import asyncio
import base64
import contextlib
import json
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
import yarl

from empiremuse.i18n.service import get_i18n
from empiremuse.music_cog import play_resolve
from empiremuse.music_cog.play_resolve import PlayResolveMixin
from empiremuse.music_cog.tracks import TracksMixin
from empiremuse.rules.cover import DEFAULT_COVER_HOSTS, MIB, HostRule, parse_cover_hosts
from empiremuse.utils.music.audio_sources import spotify_profile as module
from empiremuse.utils.music.audio_sources.spotify import PUBLIC_USER_AGENT, SpotifyClient
from empiremuse.utils.music.audio_sources.spotify_profile import (
    MAX_PLAYLISTS,
    Profile,
    ProfilePlaylist,
    SpotifyProfileReader,
    Status,
    parse_page,
)
from empiremuse.utils.music.cover_fetch import CoverError, CoverFetcher
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.music.interactions import fav_modals
from empiremuse.utils.music.models import LavalinkPlaylist
from empiremuse.wavelink.node import Node
from tests.audio.test_radio_logo import http_server
from tests.support.modais import ModalBot, adicionar_integracao

pytestmark = pytest.mark.critical

HOSTS = parse_cover_hosts(DEFAULT_COVER_HOSTS)
ART = "https://i.scdn.co/image/abc"


def pid(n):
    return f"{n:022d}"


def playlist(n, **data):
    art = {"items": [{"sources": [{"url": ART}]}]}
    return {"data": {"uri": f"spotify:playlist:{pid(n)}", "name": f"Lista {n}", "images": art} | data}


def page(items, user="ana", *, raw=None, **entry):
    entry = {"name": "Ana", "avatar": {"sources": [{"url": ART}]}, "publicPlaylistsV2": {"items": items}} | entry
    state = raw if raw is not None else json.dumps({"entities": {"items": {f"spotify:user:{user}": entry}}}).encode()
    return (
        b'<!DOCTYPE html><html><body><script id="initialState" type="text/plain">'
        + base64.b64encode(state)
        + b"</script></body></html>"
    )


def answer(body, *, status="200 OK", content_type="text/html; charset=utf-8", extra=""):
    head = f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n{extra}"
    return head.encode() + b"Connection: close\r\n\r\n" + body


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Site:
    """O ``fetch`` do leitor: devolve (ou levanta) as respostas na ordem; a última se repete."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    async def __call__(self, url):
        self.asked.append(str(url))
        result = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(result, Exception):
            raise result
        return result


def reader(*answers):
    site, clock = Site(*answers), Clock()
    return SpotifyProfileReader(HOSTS, fetch=site, clock=clock), site, clock


# ---------------------------------------------------------------------- a página


def test_the_page_lists_at_most_ten_playlists_with_links_built_by_the_bot():
    profile = parse_page(page([playlist(n) for n in range(12)]), "ana", HOSTS)
    assert (profile.status, profile.name, profile.avatar) == (Status.LISTED, "Ana", ART)
    assert [p.id for p in profile.playlists] == [pid(n) for n in range(MAX_PLAYLISTS)]
    assert profile.playlists[0] == ProfilePlaylist(pid(0), "Lista 0", ART)
    assert profile.playlists[0].url == f"https://open.spotify.com/playlist/{pid(0)}"


def test_a_profile_without_playlists_is_empty():
    assert parse_page(page([]), "ana", HOSTS).status is Status.EMPTY


def test_only_well_formed_items_enter_and_the_text_is_cleaned():
    items = [
        playlist(1, uri="spotify:playlist:curto"),
        playlist(2, uri=f"spotify:album:{pid(2)}"),
        playlist(3, uri=f"https://example.org/{pid(3)}"),
        playlist(4, uri=None),
        playlist(5, name="‮​"),
        playlist(6, name=None),
        None,
        {"data": []},
        playlist(7, name="  Boa‮\n ", images={"items": [{"sources": [{"url": "https://example.org/a.jpg"}]}]}),
        playlist(8, images="x"),
    ]
    profile = parse_page(page(items), "ana", HOSTS)
    assert profile.playlists == (ProfilePlaylist(pid(7), "Boa"), ProfilePlaylist(pid(8), "Lista 8"))


@pytest.mark.parametrize(
    "body",
    [
        b"<html></html>",
        b'<script id="initialState">%%%</script>',
        page([], raw=b"{"),
        page([], raw=b"\xff\xfe"),
        page([], raw=b"[]"),
        page([], raw=b"[" * 200_000),
        page([], user="outra"),
        page([], publicPlaylistsV2=None),
        page("x"),
        page([playlist(1, uri="spotify:playlist:curto")]),
    ],
    ids=[
        "sem estado",
        "base64",
        "json",
        "utf-8",
        "lista",
        "aninhado",
        "outro perfil",
        "sem campo",
        "tipo",
        "só inválidas",
    ],
)
def test_a_page_in_another_format_is_a_failure(body):
    with pytest.raises(CoverError) as error:
        parse_page(body, "ana", HOSTS)
    assert error.value.code == "page"


# ---------------------------------------------------------------------- o transporte


def local(port, **kwargs):
    async def loopback(host, port):
        return ["127.0.0.1"]

    return CoverFetcher(
        kwargs.pop("hosts", HostRule(False, frozenset({"open.spotify.com"}), frozenset())),
        resolve=loopback,
        public=kwargs.pop("public", lambda a: True),
        scheme="http",
        port=port,
        **kwargs,
    )


@pytest.fixture
def local_site(monkeypatch):
    """O leitor com o ``CoverFetcher`` que ele mesmo configura, desviado para o servidor local."""

    def build(port):
        monkeypatch.setattr(module, "CoverFetcher", lambda hosts, **kwargs: local(port, hosts=hosts, **kwargs))
        return SpotifyProfileReader(HOSTS)

    return build


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user", "path"),
    [
        ("joao.silva", "joao.silva"),
        ("ana-maria_1", "ana-maria_1"),
        ("a/b?c#d", "a%2Fb%3Fc%23d"),
        ("joão s", "jo%C3%A3o%20s"),
    ],
)
async def test_the_whole_id_is_one_path_segment_and_the_request_says_nothing_about_us(local_site, user, path):
    async with http_server(answer(page([playlist(1)], user=user))) as (port, seen):
        profile = await local_site(port).read(user, 1)
    request = seen[0].decode().lower()
    assert profile.status is Status.LISTED
    assert request.startswith(f"get /user/{path.lower()} http/1.1\r\n")
    assert f"user-agent: {PUBLIC_USER_AGENT}\r\n" in request and "accept-encoding: identity" in request
    assert not any(word in request for word in ("mozilla", "empire", "cookie", "referer", "@"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (answer(b"", status="404 Not Found"), "status 404"),
        (answer(b"", status="302 Found", extra="Location: https://open.spotify.com/user/outra\r\n"), "redirect"),
        (answer(b"x" * (MIB + 1)), "size"),
        (answer(page([]), content_type="application/json"), "format"),
        (answer(page([]), extra="Content-Encoding: gzip\r\n"), "encoding"),
    ],
    ids=["404", "redirect", "grande", "tipo", "comprimida"],
)
async def test_every_refused_answer_is_unavailable_and_the_log_has_only_the_reason(local_site, caplog, raw, reason):
    with caplog.at_level(logging.DEBUG):
        async with http_server(raw) as (port, seen):
            profile = await local_site(port).read("ana.segredo", 1)
    assert profile.status is Status.UNAVAILABLE and len(seen) == 1
    assert reason in caplog.text and "segredo" not in caplog.text


# ---------------------------------------------------------------------- cache e limites


@pytest.mark.asyncio
@pytest.mark.parametrize("user", ["", "..", "a\nb", "a" * 65])
async def test_an_invalid_id_never_reaches_the_site(user):
    profiles, site, _ = reader(page([]))
    assert (await profiles.read(user, 1)).status is Status.UNAVAILABLE and site.asked == []


@pytest.mark.asyncio
async def test_answers_are_cached_for_ten_minutes_and_failures_for_one():
    profiles, site, clock = reader(CoverError("status", status=404), page([playlist(1)]))
    assert [(await profiles.read("ana", 1)).status for _ in range(2)] == [Status.UNAVAILABLE] * 2
    assert len(site.asked) == 1
    clock.now += 61
    assert (await profiles.read("ana", 1)).status is Status.LISTED
    clock.now += 599
    await profiles.read("ana", 1)
    assert len(site.asked) == 2
    clock.now += 2
    await profiles.read("ana", 1)
    assert len(site.asked) == 3


@pytest.mark.asyncio
async def test_a_429_stops_every_profile_for_the_retry_after():
    profiles, site, clock = reader(CoverError("status", status=429, retry_after="120"), page([], user="bia"))
    await profiles.read("ana", 1)
    clock.now += 119
    assert (await profiles.read("bia", 2)).status is Status.UNAVAILABLE and len(site.asked) == 1
    clock.now += 2
    assert (await profiles.read("bia", 2)).status is Status.EMPTY


@pytest.mark.asyncio
async def test_at_most_twenty_requests_per_minute():
    profiles, site, clock = reader(CoverError("network"))
    for n in range(25):
        await profiles.read(f"pessoa{n}", n)
    assert len(site.asked) == module.PER_MINUTE
    clock.now += 60
    await profiles.read("outra", 99)
    assert len(site.asked) == module.PER_MINUTE + 1


@pytest.mark.regression
@pytest.mark.asyncio
async def test_one_person_has_four_requests_per_minute_and_the_others_keep_theirs():
    profiles, site, clock = reader(page([]))
    for user in (
        "a",
        "a",
        "b",
        "c",
        "d",
        "e",
        "f",
        "a",
    ):  # a repetida sai do cache e não conta; "e" e "f" passam do limite
        await profiles.read(user, 1)
    assert len(site.asked) == module.PER_PERSON
    await profiles.read("e", 2)  # a recusa a uma pessoa não vira a resposta das outras
    assert len(site.asked) == module.PER_PERSON + 1
    clock.now += 60
    await profiles.read("f", 1)
    assert len(site.asked) == module.PER_PERSON + 2


@pytest.mark.regression
@pytest.mark.asyncio
async def test_one_person_reads_one_profile_at_a_time():
    gate, asked = asyncio.Event(), []

    async def slow(url):
        asked.append(url)
        await gate.wait()
        return page([])

    profiles = SpotifyProfileReader(HOSTS, fetch=slow, clock=Clock())
    first = asyncio.ensure_future(profiles.read("ana", 1))
    while not asked:
        await asyncio.sleep(0)
    assert (await profiles.read("bia", 1)).status is Status.UNAVAILABLE and len(asked) == 1
    gate.set()
    await first
    await profiles.read("bia", 1)
    assert len(asked) == 2


@pytest.mark.asyncio
async def test_one_request_at_a_time_and_who_waited_uses_the_same_answer(monkeypatch):
    gate, running, peak, asked = asyncio.Event(), 0, 0, []

    async def slow(url):
        nonlocal running, peak
        asked.append(url)
        running += 1
        peak = max(peak, running)
        await gate.wait()
        running -= 1
        return page([playlist(1)])

    profiles = SpotifyProfileReader(HOSTS, fetch=slow, clock=Clock())
    reads = [asyncio.ensure_future(profiles.read(user, n)) for n, user in enumerate(("ana", "ana", "ana", "bia"))]
    while not asked:
        await asyncio.sleep(0)
    monkeypatch.setattr(module, "QUEUE_WAIT_S", 0)
    assert (await profiles.read("carla", 9)).status is Status.UNAVAILABLE  # não esperou a vez
    gate.set()
    await asyncio.gather(*reads)
    assert peak == 1 and len(asked) == 2


# ---------------------------------------------------------------------- o que a pessoa vê


def stub_reader(monkeypatch, target, profile):
    read = AsyncMock(return_value=profile)
    monkeypatch.setattr(target, "profile_reader", lambda hosts: NS(read=read))
    return read


async def resolve_profile(query):
    bot = NS(spotify=object(), config={"COVER_HOSTS": DEFAULT_COVER_HOSTS}, pool=NS(i18n=get_i18n()))
    inter = NS(response=NS(defer=AsyncMock()), guild=NS(id=1, preferred_locale=None), author=NS(id=7))
    req = NS(
        bot=bot, inter=inter, query=query, info={"entries": []}, profile_avatar=None, sc_match=None, selected_title=None
    )
    await PlayResolveMixin._play_profile_playlists(NS(bot=bot), req)
    return req


LISTED = Profile(Status.LISTED, "Ana", ART, (ProfilePlaylist(pid(1), "Uma"),))


@pytest.mark.asyncio
async def test_play_offers_the_listed_playlists(monkeypatch):
    read = stub_reader(monkeypatch, play_resolve, LISTED)
    req = await resolve_profile("https://open.spotify.com/user/joao.silva?si=x")
    read.assert_awaited_once_with("joao.silva", 7)
    assert req.info["entries"] == [{"title": "Uma", "url": f"https://open.spotify.com/playlist/{pid(1)}"}]
    assert req.matches and req.selected_title == "Ana"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "text"), [(Status.EMPTY, "nenhuma playlist pública"), (Status.UNAVAILABLE, "tente de novo")]
)
async def test_without_a_list_play_and_the_integration_explain_and_offer_the_pasted_link(monkeypatch, status, text):
    for target in (play_resolve, fav_modals):
        stub_reader(monkeypatch, target, Profile(status))
    with pytest.raises(GenericError) as error:
        await resolve_profile("https://open.spotify.com/user/ana")
    bot = ModalBot()
    bot.spotify = object()
    inter = await adicionar_integracao(bot, url="https://open.spotify.com/user/ana")
    for shown in (str(error.value), inter.texto):
        assert text in shown and "link de uma playlist pública" in shown
    assert bot.salvos_usuario == []


# ---------------------------------------------------------------------- links


def client(monkeypatch, tmp_path, location=None):
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path))
    spotify = SpotifyClient(client_id="id", client_secret="segredo")
    spotify.short_link_location = AsyncMock(return_value=location)
    spotify.request = AsyncMock(side_effect=AssertionError("chamou a API"))
    return spotify


def fake_bot():
    def no_session(*_, **__):
        raise AssertionError("usou a sessão do bot")

    return NS(session=NS(get=no_session), pool=NS(playlist_cache={}), music=NS(nodes={}))


def album_track(n):
    link = {"spotify": f"https://open.spotify.com/x/{n}"}
    album = {"name": "A", "total_tracks": 2, "images": [{"url": ART}], "external_urls": link}
    artist = {"name": "B", "external_urls": link}
    return {"id": str(n), "name": f"M{n}", "duration_ms": 1, "artists": [artist], "external_urls": link, "album": album}


@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "link",
    [
        "https://example.org/x",
        f"https://example.org/playlist/{pid(1)}",
    ],
)
async def test_links_checked_by_exact_host_make_no_request(monkeypatch, tmp_path, link):
    spotify = client(monkeypatch, tmp_path)
    assert await spotify.get_tracks(fake_bot(), 1, link) is None
    spotify.short_link_location.assert_not_awaited()


@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    [
        None,
        f"https://open.spotify.com.example.org/playlist/{pid(1)}",
        "https://spotify.link/outro",
        "https://open.spotify.com/user/ana",
        "/playlist/relativo",
    ],
)
async def test_the_destination_of_a_short_link_is_checked_like_any_link(monkeypatch, tmp_path, location):
    spotify = client(monkeypatch, tmp_path, location)
    with pytest.raises(GenericError):
        await spotify.get_tracks(fake_bot(), 1, "https://spotify.link/abc")


@pytest.mark.regression
@pytest.mark.asyncio
async def test_a_short_link_opens_and_the_shown_link_is_built_from_the_id(monkeypatch, tmp_path):
    spotify = client(monkeypatch, tmp_path, f"https://open.spotify.com/intl-pt/playlist/{pid(1)}?si=x&utm=y")
    items = [{"track": album_track(n)} for n in (1, 2)]
    spotify.get_playlist_info = AsyncMock(return_value={"name": "L", "images": [], "tracks": {"items": items}})
    result = await spotify.get_tracks(fake_bot(), 1, "https://spotify.link/abc?x=1")
    spotify.short_link_location.assert_awaited_once_with(yarl.URL("https://spotify.link/abc?x=1"))
    spotify.get_playlist_info.assert_awaited_once_with(pid(1))
    assert result.url == f"https://open.spotify.com/playlist/{pid(1)}" and len(result.tracks) == 2


@pytest.mark.asyncio
async def test_the_redirect_is_read_but_not_followed():
    target = f"https://open.spotify.com/playlist/{pid(1)}"
    hosts = HostRule(False, frozenset({"spotify.link"}), frozenset())
    url = yarl.URL("https://spotify.link/abc")
    async with http_server(answer(b"", status="307 Temporary Redirect", extra=f"Location: {target}\r\n")) as (
        port,
        seen,
    ):
        assert await local(port, hosts=hosts).location(url) == target
        assert len(seen) == 1
        with pytest.raises(CoverError) as error:
            await local(port, hosts=hosts, public=lambda a: False).location(url)
        assert error.value.code == "address" and len(seen) == 1


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_short_link_is_resolved_once_and_the_connection_uses_that_answer():
    answers = iter([["127.0.0.1"], ["10.0.0.1"]])

    async def changing(host, port):
        return next(answers)

    hosts = HostRule(False, frozenset({"spotify.link"}), frozenset())
    async with http_server(answer(b"", status="302 Found", extra="Location: /x\r\n")) as (port, seen):
        fetcher = CoverFetcher(hosts, resolve=changing, public=lambda a: a == "127.0.0.1", scheme="http", port=port)
        assert await fetcher.location(yarl.URL("https://spotify.link/abc")) == "/x"
    assert len(seen) == 1 and next(answers) == ["10.0.0.1"]


# ---------------------------------------------------------------------- o nó de áudio


class AudioNode:
    """Um ``Node`` de verdade com a sessão HTTP falsa: guarda o que foi pedido e devolve uma playlist de ``source``."""

    def __init__(self, source="spotify", **cache):
        self.asked, self.cache = [], cache
        self.node = Node.__new__(Node)
        self.node.version, self.node.identifier, self.node.password = 4, "no", "x"
        self.node.rest_uri, self.node.session = "http://127.0.0.1:1", self
        self.node._client = NS(bot=NS(pool=NS(playlist_cache=self.cache)))
        info = {
            "identifier": "x",
            "title": "M",
            "author": "B",
            "length": 1,
            "sourceName": source,
            "uri": "",
            "isStream": False,
        }
        self.answer = {"info": {"name": "L"}, "pluginInfo": {}, "tracks": [{"encoded": "E", "info": info}]}

    @contextlib.asynccontextmanager
    async def get(self, url, **_):
        self.asked.append(parse_qs(urlsplit(url).query)["identifier"][0])
        yield NS(status=200, json=AsyncMock(return_value={"loadType": "playlist", "data": self.answer}))

    async def load(self, query):
        return await self.node._get_tracks(query, playlist_cls=LavalinkPlaylist, requester=1)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_cache_key_and_the_link_sent_to_the_node_come_from_the_same_reader():
    node, link = AudioNode(), f"https://open.spotify.com/playlist/{pid(1)}"
    result = await node.load(f"https://open.spotify.com/intl-pt/playlist/{pid(1)}?si=x")
    assert node.asked == [link] and result.url == link and list(node.cache) == [f"spotify:playlist:{pid(1)}"]


@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "source", "key", "url"),
    [
        (
            "https://www.youtube.com/playlist?list=PL1",
            "youtube",
            "youtube:PL1",
            "https://www.youtube.com/playlist?list=PL1",
        ),
        ("https://music.youtube.com/playlist?list=PL1&si=x", "youtube", "youtube:PL1", None),
        ("https://example.org/a?list=PL1", "outra", None, "https://example.org/a?list=PL1"),
        ("https://example.org/a", "spotify", None, ""),
    ],
    ids=["youtube", "youtube music", "outro site", "spotify sem link reconhecido"],
)
async def test_other_links_go_to_the_node_as_they_came(query, source, key, url):
    node = AudioNode(source)
    result = await node.load(query)
    assert node.asked == [query] and list(node.cache) == ([key] if key else [])
    assert url is None or result.url == url


@pytest.mark.critical
@pytest.mark.asyncio
@pytest.mark.parametrize("sources", [["spotify"], []], ids=["nó com Spotify", "nó sem Spotify"])
async def test_a_pasted_link_loads_by_the_node_or_by_the_bot(monkeypatch, sources):
    link, audio = f"https://open.spotify.com/playlist/{pid(1)}", AudioNode()
    node = audio.node
    node.info, node.search_providers, node.players = {"sourceManagers": sources}, ["ytsearch"], {}
    node.available, node.get_tracks = True, node._get_tracks
    monkeypatch.setattr(Node, "is_available", True)
    by_the_bot = AsyncMock(return_value=["faixa"])
    spotify = NS(get_tracks=by_the_bot)
    pool = NS(
        config={"FORCE_USE_DEEZER_CLIENT": False}, spotify=spotify, deezer=NS(get_tracks=AsyncMock(return_value=None))
    )
    bot = NS(music=NS(nodes={"no": node}), pool=pool, spotify=spotify)
    monkeypatch.setattr("empiremuse.music_cog.tracks.ensure_link_is_public", AsyncMock())
    cog = TracksMixin()
    cog.bot = bot
    tracks, _ = await cog.get_tracks(link + "?si=x>", NS(guild=None), NS(id=1), source=False)
    if sources:
        assert tracks.url == link and audio.asked == [link] and not by_the_bot.await_count
    else:
        assert tracks == ["faixa"] and audio.asked == [] and by_the_bot.await_count == 1


@pytest.mark.critical
@pytest.mark.asyncio
async def test_a_short_link_without_https_gets_an_explanation(monkeypatch):
    monkeypatch.setattr("empiremuse.music_cog.tracks.ensure_link_is_public", AsyncMock())
    cog = TracksMixin()
    cog.bot = NS(pool=NS(i18n=get_i18n()))
    with pytest.raises(GenericError, match="precisa começar com"):
        await cog.get_tracks("http://spotify.link/abc", NS(guild=NS(id=1, preferred_locale=None)), NS(id=1))
