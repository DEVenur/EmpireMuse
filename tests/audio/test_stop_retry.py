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
async def test_a_stop_retry_preserves_the_replacement_song(monkeypatch):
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
        await player.play(second)
        player.last_track = second

    node.session = NS(patch=patch)
    monkeypatch.setattr(wavelink.node, "asyncio", NS(sleep=start_replacement))
    await player.play(first)
    await player.stop()
    while not player.event_queue.empty():
        await event_steps._he_track_end(player, player.event_queue.get_nowait())

    assert player.current is second
    assert player.current_encoded == playing == second.id
