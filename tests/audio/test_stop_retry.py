"""Uma repetição do PATCH de stop não deve parar a música que começou durante a espera."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from empiremuse import wavelink
from empiremuse.utils.music.models import LavalinkPlayer, event_steps


@pytest.mark.asyncio
@pytest.mark.regression
@pytest.mark.parametrize("saving", [False, True], ids=["replacement-on-the-node", "resource-saving"])
async def test_a_stop_retry_only_stops_the_old_song(monkeypatch, saving):
    node = wavelink.Node.__new__(wavelink.Node)
    node.version, node.session_id, node.rest_uri, node.identifier = 4, 1, "http://local", "local"
    node._trusted_encoded, node._websocket = {"A", "B"}, NS(headers={})
    player = LavalinkPlayer.__new__(LavalinkPlayer)
    wavelink.Player.__init__(player, NS(dispatch=Mock()), 1, node)
    player.filters, player.queue, player.locked, player.event_queue = {}, [], False, asyncio.Queue()
    playing, failed = None, False

    @asynccontextmanager
    async def patch(*, json, **kwargs):
        nonlocal playing, failed
        encoded = json["encodedTrack"]
        if encoded is None and not failed:
            failed = True
            yield NS(status=503, json=AsyncMock(return_value={}))
            return
        if encoded is None:
            await player.hook(wavelink.TrackEnd({"node": node, "track": {"encoded": playing}, "reason": "STOPPED"}))
        playing = encoded
        yield NS(status=200, json=AsyncMock(return_value={}))

    first, second = (NS(id=encoded, source_name="local") for encoded in ("A", "B"))

    async def start_replacement(delay):
        player.last_track = second
        if saving:  # como ``_pn_start`` com ``auto_pause``: vira a atual sem ir ao nó
            player.current, player.current_encoded = second, None
        else:
            await player.play(second)

    node.session = NS(patch=patch)
    monkeypatch.setattr(wavelink.node, "asyncio", NS(sleep=start_replacement))
    await player.play(first)
    await player.stop()
    while not player.event_queue.empty():
        await event_steps._he_track_end(player, player.event_queue.get_nowait())

    assert player.current is second
    assert player.current_encoded == playing == (None if saving else second.id)


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_stop_retry_does_not_stop_the_same_song_started_again(monkeypatch):
    node = wavelink.Node.__new__(wavelink.Node)
    node.version, node.session_id, node.rest_uri, node.identifier = 4, 1, "http://local", "local"
    node._trusted_encoded, node._websocket = {"A"}, NS(headers={})
    player = LavalinkPlayer.__new__(LavalinkPlayer)
    wavelink.Player.__init__(player, NS(dispatch=Mock()), 1, node)
    player.filters = {}
    playing, failed = None, False

    @asynccontextmanager
    async def patch(*, json, **kwargs):
        nonlocal playing, failed
        if json["encodedTrack"] is None and not failed:
            failed = True
            yield NS(status=503, json=AsyncMock(return_value={}))
            return
        playing = json["encodedTrack"]
        yield NS(status=200, json=AsyncMock(return_value={}))

    song = NS(id="A", source_name="local")

    async def start_again(delay):
        await player.play(song)  # a mesma instância volta a tocar (repetir, ⏮) durante a espera

    node.session = NS(patch=patch)
    monkeypatch.setattr(wavelink.node, "asyncio", NS(sleep=start_again))
    await player.play(song)
    await player.stop()

    assert player.current is song
    assert playing == player.current_encoded == "A"
