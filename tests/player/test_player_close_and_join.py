"""O player que fecha diz que está fechando na hora, e a volta à call que falha chega a quem pediu a entrada."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import asyncio

import pytest

from empiremuse.utils.music.models import LavalinkPlayer
from empiremuse.wavelink.player import Player as NodePlayer

pytestmark = [pytest.mark.asyncio, pytest.mark.regression]


async def test_destroy_marks_the_player_as_closing_before_returning_and_runs_once():
    player = LavalinkPlayer.__new__(LavalinkPlayer)
    player.bot = NS(loop=asyncio.get_running_loop(), pool=NS())
    player.guild_id, player._last_guild, player.is_closing = 1, NS(id=1), False
    player.process_destroy = AsyncMock()
    await player.destroy()
    assert player.is_closing
    closing = player.closing
    await player.destroy()
    await closing
    assert player.closing is closing and player.process_destroy.await_count == 1


def lost_call():
    """Um player cujo bot o Discord já tirou da call, com o cliente de voz antigo ainda lá."""
    channel = NS(id=50, connect=AsyncMock(side_effect=TimeoutError("sem resposta")))
    guild = NS(voice_client=Mock(), me=NS(voice=None))
    bot = NS(get_guild=lambda _: guild, get_channel=lambda _: channel, music=NS(players={1: None}))
    player = NodePlayer.__new__(NodePlayer)
    player.bot, player.guild_id = bot, 1
    return player


async def test_a_reconnect_that_failed_reaches_who_asked_to_join(caplog):
    with pytest.raises(TimeoutError):
        await lost_call().connect(50)
    assert "Falha em connect" in caplog.text


async def test_a_reconnect_of_the_player_itself_goes_on_after_the_failure(caplog):
    from empiremuse.utils.music.models.helpers import rejoin

    await rejoin(lost_call(), 50)
    assert "Falha em connect" in caplog.text
