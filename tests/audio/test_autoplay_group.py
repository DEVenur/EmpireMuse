"""A próxima do autoplay pelo gosto da call (I8c): de nome a música, a reserva quando o Last.fm ou o Deezer não ajudam, e o que nunca sai daqui."""

import asyncio
import logging
import random
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest

from empiremuse.utils.deezer_gate import DeezerDown
from empiremuse.utils.music.models import next_song
from empiremuse.utils.music.models.autoqueue_steps import _aq_report_failure
from empiremuse.utils.music.models.next_song import choose_song
from empiremuse.utils.radio.lastfm_feed import LastFmMissing, LastFmUnavailable
from empiremuse.wavelink import TrackLoadError
from tests.support.player_world import BOT_ID
from tests.support.taste_world import TasteWorld, artist_of, track

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]


async def chosen(world, now=None):
    return (await choose_song(world.player, now or world.player.current, random.Random(1))).track


async def test_the_choice_is_a_deezer_song_with_cover_length_and_where_it_came_from():
    found = await chosen(TasteWorld(similar={"Agora": ["Parecida"]}))

    assert (found.info["title"], found.author, found.duration) == ("Parecida", artist_of("Parecida"), 200_000)
    assert found.info["sourceName"] == "deezer" and found.thumb == "https://cover/x.jpg"
    assert found.info["extra"]["related"]["title"] == "Agora" and found.autoplay and found.requester == 900


async def test_the_song_deezer_does_not_have_gives_way_three_times_then_the_reserve():
    names = ["A", "B", "C", "D"]

    second = TasteWorld(similar={"Agora": names[:2]}, missing=["A"])
    assert (await chosen(second)).info["title"] == "B"

    none = TasteWorld(similar={"Agora": names}, missing=names, node=["Reserva"])
    assert (await chosen(none)).title == "Reserva" and len(none.searched) == 4  # três nomes e a busca da reserva


async def test_with_deezer_down_the_song_goes_by_name():
    world = TasteWorld(similar={"Agora": ["Parecida"]})
    world.deezer = DeezerDown()

    found = await chosen(world)

    assert (found.info["title"], found.info["sourceName"]) == ("Parecida", "last.fm") and len(world.searched) == 1


@pytest.mark.parametrize("state", ["unknown", "down", "without_key", "broken"])
async def test_without_lastfm_the_reserve_starts_from_the_song_now(state, caplog):
    world = TasteWorld(node=["Reserva"])
    world.lastfm = {
        "down": LastFmUnavailable(),
        "without_key": LastFmMissing(),
        "broken": RuntimeError("https://ws.audioscrobbler.com/?api_key=SEGREDO&track=Agora"),
    }.get(state)

    with caplog.at_level(logging.DEBUG):
        found = await chosen(world)

    assert found.title == "Reserva" and world.searched == ["dzrec:Agora"]
    assert "SEGREDO" not in caplog.text and "Agora" not in caplog.text


async def test_the_reserve_keeps_the_windows_the_refusals_and_the_kind_of_recording():
    world = TasteWorld(node=["Tocou", "Recusada", "Outra (Ao Vivo)", "Na fila", "Livre", "Livre 2"])
    world.player.queue.append(track("Na fila"))
    world.player.song_started(track("Tocou"))
    world.player.refuse_suggestions([track("Recusada")])

    assert (await chosen(world)).title == "Livre"


async def test_the_reserve_never_brings_the_song_now_nor_a_live_stream():
    world = TasteWorld(node=["Agora", "Ao vivo", "Livre"])
    nodes = world.player.node.get_tracks

    async def with_stream(query, **kw):
        found = await nodes(query, **kw)
        found[1].is_stream = True
        return found

    world.player.node.get_tracks = with_stream
    assert (await chosen(world)).title == "Livre"


async def test_a_source_of_the_reserve_that_hangs_gives_way_to_the_next(monkeypatch):
    monkeypatch.setattr(next_song, "SOURCE_S", 0)
    world = TasteWorld()
    world.player.node.search_providers = ["scsearch"]

    async def node(query, **_):
        if query.startswith("dzrec:"):
            await asyncio.Event().wait()
        return [track("Reserva", BOT_ID)]

    world.player.node.get_tracks = node
    assert (await chosen(world)).title == "Reserva"


@pytest.mark.regression
async def test_a_hung_related_search_leaves_time_for_the_same_starts_artist(monkeypatch):
    world = TasteWorld()
    world.player.played.append(track("Antiga"))
    now = 100.0
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: now)

    async def node(query, **_):
        nonlocal now
        if query.startswith("dzrec:"):
            while True:
                now += 0.25
                await asyncio.sleep(0)
        return [track("Reserva", BOT_ID)] if query.endswith(f":{artist_of('Agora')}") else []

    world.player.node.get_tracks = node
    found = await chosen(world)
    assert found is not None and found.title == "Reserva"


async def test_a_source_of_the_reserve_that_fails_leaves_its_error_for_the_notice():
    world = TasteWorld()

    async def broken(query, **_):
        raise RuntimeError("fora")

    world.player.node.get_tracks = broken
    choice = await choose_song(world.player, world.player.current, random.Random(1))

    assert choice.track is None and isinstance(choice.error, RuntimeError)


@pytest.mark.regression
@pytest.mark.parametrize("load_error", [False, True])
async def test_the_failure_shown_in_the_channel_goes_to_the_log_by_type_only(load_error, caplog):
    said = "https://api.spotify.com/v1/search?q=Artista"
    error = RuntimeError(said)
    if load_error:
        error = TrackLoadError(
            NS(identifier="no-1"), "", {"exception": {"message": said, "cause": said, "severity": "common"}}
        )
    world = TasteWorld()
    world.player.text_channel, world.player.node.identifier = NS(send=AsyncMock()), "no-1"

    with caplog.at_level(logging.DEBUG), patch("asyncio.sleep", AsyncMock()):
        await _aq_report_failure(world.player, error)

    assert type(error).__name__ in caplog.text and "spotify" not in caplog.text
    assert [record.levelname for record in caplog.records] == ["WARNING" if load_error else "ERROR"]
    world.player.text_channel.send.assert_awaited_once()


@pytest.mark.parametrize(
    ("source", "uri"),
    [
        ("http", "https://cdn.example.com/minha-gravacao.mp3"),
        ("soundcloud", "https://soundcloud.com/eu/demo/s-AbCdEf1"),
    ],
)
async def test_what_is_private_is_never_told_to_lastfm(source, uri):
    world = TasteWorld(node=["Reserva"])
    private = track("Segredo", uri=uri, source=source)
    world.player.current = world.player.last_track = private
    world.player.song_started(private)
    await world.settle()

    assert world.asked == [] and world.player.taste.asked == ()
