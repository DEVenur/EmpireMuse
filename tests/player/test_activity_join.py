"""Abertura da Activity com o player ocioso."""

import asyncio
from unittest.mock import AsyncMock

import disnake
import pytest

from empiremuse.utils.music.models import playback_steps
from tests.support.player_world import World

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]


@pytest.fixture
def world(monkeypatch):
    world = World(people=1)
    world.without_player()
    monkeypatch.setattr(disnake, "VoiceChannel", type(world.channel))
    monkeypatch.setattr(playback_steps, "go_idle", AsyncMock())
    return world


async def open_player(world):
    world.service.open_activity(1, 1)
    await asyncio.gather(*world.service._tasks)


async def test_opens_once_and_waits_for_music(world):
    started, release = asyncio.Event(), asyncio.Event()

    async def read(*args, **kwargs):
        started.set()
        await release.wait()
        return world.guild_data

    world.bot.get_data.side_effect = read
    world.service.open_activity(1, 1)
    await started.wait()
    world.join(2)
    world.service.open_activity(1, 2)
    assert len(world.service._tasks) == 1
    release.set()
    await asyncio.gather(*world.service._tasks)
    assert world.player.done == [("connect", 50)]
    assert not world.player.queue and world.player.current is None
    playback_steps.go_idle.assert_awaited_once_with(world.player)


@pytest.mark.parametrize("case", ["away", "stage", "bot", "elsewhere", "permission", "blocked"])
async def test_skips_unavailable_call(world, case, monkeypatch):
    if case == "away":
        world.people[1].voice = None
    elif case == "stage":
        monkeypatch.setattr(disnake, "VoiceChannel", disnake.TextChannel)
    elif case == "bot":
        world.guild.me.voice = world.people[1].voice
    elif case == "elsewhere":
        world.bot.music.players[1] = world.player
        world.player.channel_id = 51
    elif case == "permission":
        world.bot_perms["connect"] = False
    else:
        monkeypatch.setattr(world.service, "_banned", lambda uid: True)
    await open_player(world)
    assert not world.created
    assert not world.player.done
    playback_steps.go_idle.assert_not_awaited()


async def test_leaving_during_creation_discards_the_idle_player(world):
    cog = world.bot.get_cog("Music")
    build = cog.build_player

    async def leave(*args, **kwargs):
        player = await build(*args, **kwargs)
        world.people[1].voice = None
        world.channel.voice_states.pop(1)
        return player

    cog.build_player = leave
    await open_player(world)
    assert world.player.done == ["destroy"]
    assert not world.bot.music.players
