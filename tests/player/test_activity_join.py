"""Abertura da Activity com o player ocioso."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import disnake
import pytest

from empiremuse.cogs.music import Music
from empiremuse.utils.music.models import playback_steps
from tests.support.player_world import Player, World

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


def real_creation(world):
    """O ``build_player`` de verdade; o nó só registra o player dublê, ou devolve o que o servidor já tem."""
    music = world.cog(Music)
    music.get_best_node = AsyncMock(return_value=NS(identifier="LOCAL"))
    world.bot.get_cog = lambda name: music
    data = {"prefix": None, "custom_skins": {}, "custom_skins_static": {}}
    world.bot.get_global_data = AsyncMock(return_value=data)
    world.bot.default_prefix = "!"
    world.guild_data["player_controller"]["message_id"] = None
    world.guild_data.update(default_player_volume=100, enable_restrict_mode=False, autoplay=False)
    world.pool.check_skin = world.pool.check_static_skin = lambda skin: skin
    music.extra_hints = []

    def get_player(guild_id, **kwargs):
        if (player := world.bot.music.players.get(guild_id)) is None:
            player = Player(world, None, [], channel_id=None, text_channel=kwargs["channel"], message=NS())
            player.setup_hints = player.process_hint = Mock()
            player.apply_permanent_voice_status = AsyncMock()
            world.created.append(player)
            world.player = world.bot.music.players[guild_id] = player
        return player

    world.bot.music.get_player = get_player


async def test_a_creation_that_fails_after_registering_is_undone_and_retried(world, monkeypatch):
    real_creation(world)
    world.guild_data["default_player_volume"] = 50
    monkeypatch.setattr(Player, "set_volume", AsyncMock(side_effect=OSError))
    await open_player(world)
    assert world.player.done == ["destroy"] and not world.bot.music.players

    monkeypatch.setattr(Player, "set_volume", AsyncMock())
    await open_player(world)
    assert len(world.created) == 2 and world.player.done == [("connect", 50)]


async def test_a_refusal_keeps_the_player_resumed_during_creation(world):
    real_creation(world)

    async def resume(*args, **kwargs):
        world.bot.music.get_player(1, channel=None)  # a retomada registra e termina antes de a criação chegar ao nó
        world.leave(1)
        return data

    data = world.bot.get_global_data.return_value
    world.bot.get_global_data.side_effect = resume
    await open_player(world)
    assert len(world.created) == 1 and world.bot.music.players[1] is world.player
    assert world.player.done == []


@pytest.mark.regression
async def test_failed_command_creation_removes_its_own_player(world, monkeypatch):
    real_creation(world)
    world.guild_data["default_player_volume"] = 50
    monkeypatch.setattr(Player, "set_volume", AsyncMock(side_effect=OSError))
    inter = world.inter(1)
    with pytest.raises(OSError):
        await world.bot.get_cog("Music").create_player(inter, world.bot, world.guild, inter.channel)
    assert world.player.done == ["destroy"] and not world.bot.music.players
