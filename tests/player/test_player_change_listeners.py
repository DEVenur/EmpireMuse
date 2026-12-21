"""Quem ouve as mudanças do player (a tela ao vivo) é avisado depois do efeito, com o lock livre; uma recusa não avisa ninguém."""

from unittest.mock import AsyncMock

import pytest

from empiremuse.player.results import Actor, Done, Refused, Voted
from tests.support.player_world import World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

ME = Actor(1, guild_id=1)


def listening(**kw):
    """Uma call e o que o ouvinte viu a cada aviso: o último efeito, os votos abertos e o lock."""
    world, seen = World(**kw), []
    player = world.player
    world.service.add_change_listener(
        lambda: seen.append((player.done[-1:], len(player.votes.ballots), player.control_lock.busy))
    )
    return world, seen


async def test_an_action_tells_once_after_its_effect_with_the_lock_free():
    world, seen = listening()

    result = await world.service.volume(ME, 40)

    assert isinstance(result, Done)
    assert seen == [([("volume", 40)], 0, False)]


async def test_a_vote_tells_even_before_it_passes():
    world, seen = listening(people=3, requester=2)

    result = await world.service.skip(ME, expected_track="atual")

    assert isinstance(result, Voted) and not result.passed
    assert seen == [([], 1, False)]


async def test_a_refusal_tells_nobody():
    world, seen = listening(requester=2)

    refused = [await world.service.skip(ME, expected_track="outra"), await world.service.volume(Actor(9), 10)]

    assert all(isinstance(result, Refused) for result in refused)
    assert seen == []


async def test_a_vote_that_passes_because_someone_left_tells():
    world, seen = listening(people=4, requester=2, queue=[song("b", 2)])
    await world.service.skip(ME, expected_track="atual")
    seen.clear()
    world.leave(3), world.leave(4)

    await world.service.settle(world.player)
    await world.service.settle(world.player)  # nada mais mudou

    assert seen == [(["next"], 0, False)]


async def test_an_answer_that_failed_still_tells_what_was_done():
    world, seen = listening()

    with pytest.raises(RuntimeError):
        await world.service.volume(ME, 40, announce=AsyncMock(side_effect=RuntimeError("Discord fora")))

    assert seen == [([("volume", 40)], 0, False)]


async def test_a_listener_that_fails_does_not_undo_the_action(caplog):
    world = World()
    seen = []

    def broken():
        raise RuntimeError("defeito")

    world.service.add_change_listener(broken)
    world.service.add_change_listener(lambda: seen.append(1))

    result = await world.service.volume(ME, 40)

    assert isinstance(result, Done)
    assert (seen, len(caplog.records)) == ([1], 1)
