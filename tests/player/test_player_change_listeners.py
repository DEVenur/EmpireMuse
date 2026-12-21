"""Quem ouve as mudanças do player (a tela ao vivo) é avisado depois do efeito, com o lock livre; uma recusa não avisa ninguém."""

from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from empiremuse.player import queue_ops
from empiremuse.player.results import Actor, Done, Refused, Voted
from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused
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


@pytest.mark.regression
@pytest.mark.parametrize("door", ["panel", "command"])
async def test_the_songs_that_leave_the_queue_because_the_bot_did_not_enter_are_told(monkeypatch, door):
    world = World(current=None, queue=[])
    player, seen = world.player, []
    world.guild.me.voice = player.channel_id = None
    world.service.add_change_listener(lambda: seen.append((len(player.queue), player.control_lock.busy)))
    monkeypatch.setattr("empiremuse.player.enqueue.join_voice", AsyncMock(side_effect=ConnectionError))
    connect = AsyncMock(side_effect=ConnectionError) if door == "command" else None

    with pytest.raises(ConnectionError) if connect else nullcontext():
        await world.do.enqueue(ME, [song("x", 1)], connect=connect)

    assert seen == [(1, False), (0, False)]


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


# ---------------------------------------------------------------------- fila, pedidos, desfazer e rádio


async def undo(world):
    cleared = await world.service.queue_clear(ME)
    world.heard.clear()
    return await world.service.queue_undo(ME, cleared.fields["undo"]["id"])


QUEUE_ACTIONS = {
    "queue_remove": lambda world: world.service.queue_remove(ME, ["b"]),
    "queue_clear": lambda world: world.service.queue_clear(ME),
    "queue_move": lambda world: world.service.queue_move(ME, ["c"], position=1),
    "queue_rotate": lambda world: world.service.queue_rotate(ME, "c"),
    "queue_shuffle": lambda world: world.service.queue_shuffle(ME),
    "queue_reverse": lambda world: world.service.queue_reverse(ME),
    "queue_jump": lambda world: world.do.queue_jump(ME, "c"),
    "queue_undo": undo,
    "enqueue": lambda world: world.service.enqueue(ME, [song("nova")]),
    "enqueue_now": lambda world: world.service.enqueue(ME, [song("nova")], now=True),
    "enqueue_replace": lambda world: world.service.enqueue(ME, [song("nova")], replace=True),
}


@pytest.mark.parametrize("role", ["staff", "nobody"])
@pytest.mark.parametrize("name", QUEUE_ACTIONS)
async def test_every_queue_action_tells_after_its_effect_and_a_refusal_never(monkeypatch, name, role):
    """O DJ de verdade faz todas; a pessoa sem cargo só pede no fim da fila. Quem ouve vê a fila já mudada e o lock livre."""
    # o sorteio de verdade pode repetir a ordem
    monkeypatch.setattr(queue_ops, "random", NS(sample=lambda tracks, _: tracks[::-1]))
    world = World(requester=2, queue=[song(uid, 2) for uid in "bcde"], staff={1} if role == "staff" else ())
    player, world.heard = world.player, []
    state = lambda: (player.queue.version, player.current.unique_id, player.control_lock.busy)  # noqa: E731
    world.service.add_change_listener(lambda: world.heard.append(state()))
    before = state()

    if role == "nobody" and name == "queue_undo":
        result = await world.service.queue_undo(ME, "outro")
    else:
        result = await QUEUE_ACTIONS[name](world)

    if role == "staff" or name in ("enqueue", "enqueue_now"):
        assert isinstance(result, Done) and world.heard == [state()] and state() != before
    else:
        assert isinstance(result, Refused) and world.heard == [] and state() == before


async def test_a_request_that_starts_the_player_tells_when_the_song_plays():
    world, heard = World(current=None), []
    player = world.player
    world.service.add_change_listener(lambda: heard.append(getattr(player.current, "unique_id", None)))

    await world.service.enqueue(ME, [song("nova")])

    assert heard == [None, "nova"]  # na fila e depois tocando


@pytest.mark.parametrize("operation", ["radio_play", "radio_leave"])
@pytest.mark.parametrize(
    ("raised", "answer", "told"),
    [
        (None, Done, 1),
        ("jukebox.radio.vote.opened", Voted, 1),
        ("jukebox.radio.restricted", Refused, 0),
    ],
)
async def test_a_radio_action_tells_when_it_acts_or_opens_a_vote(operation, raised, answer, told):
    world, seen = listening(radio_mode=object())
    effect = AsyncMock(side_effect=RadioRefused(raised) if raised else None, return_value=("jukebox.radio.started", {}))
    if operation == "radio_play" and answer is Voted:
        effect = AsyncMock(return_value=(raised, {}))  # ao entrar, a votação aberta é a resposta, não uma recusa
    view = NS(votes=1, needed=2)
    world.pool.radio.jukebox = NS(play_live=effect, leave=effect, check_live=AsyncMock(), vote_view=lambda _: view)

    result = await getattr(world.service, operation)(ME, *(["uuid"] if operation == "radio_play" else []))

    assert isinstance(result, answer) and len(seen) == told


@pytest.mark.regression
async def test_a_request_that_opens_the_radio_vote_tells_even_without_the_song():
    world, seen = listening(radio_mode=object())
    leave = AsyncMock(side_effect=RadioRefused("jukebox.radio.vote.opened"))
    world.pool.radio.jukebox = NS(leave_for_music=leave, vote_view=lambda _: NS(votes=1, needed=2))

    result = await world.service.enqueue(ME, [song("nova")], leave_radio=True)

    assert isinstance(result, Refused) and result.fields["reason"] == "vote_opened"
    assert seen == [([], 0, False)]


# ---------------------------------------------------------------------- recusa no meio da ação e efeito que falha


@pytest.mark.regression
async def test_a_song_that_entered_the_queue_tells_even_if_playing_it_fails():
    world, seen = listening(staff={1})
    world.player.track_end = AsyncMock(side_effect=RuntimeError("nó fora"))

    with pytest.raises(RuntimeError, match="nó fora"):
        await world.service.enqueue(ME, [song("nova")], now=True)

    assert len(world.player.queue) == 1 and seen == [([], 0, False)]


@pytest.mark.parametrize("moment", ["decision", "answer"])
async def test_a_refusal_decided_inside_the_action_tells_nobody(moment):
    """Aceita na porta e recusada depois: pela regra de quem pode, ou porque a música escolhida saiu da fila durante a resposta."""
    world, seen = listening(queue=[song("b", 2)], staff={1} if moment == "answer" else ())
    answer = AsyncMock(side_effect=lambda _: world.player.queue.clear())

    result = await world.do.queue_jump(ME, "b", announce=answer)

    assert isinstance(result, Refused) and answer.await_count == (moment == "answer")
    assert seen == []


@pytest.mark.parametrize("answer_fails", [False, True])
async def test_an_effect_that_fails_tells_nobody(answer_fails):
    world, seen = listening()
    world.player.set_volume = AsyncMock(side_effect=RuntimeError("nó fora"))
    announce = AsyncMock(side_effect=RuntimeError("Discord fora") if answer_fails else None)

    with pytest.raises(RuntimeError, match="nó fora"):
        await world.service.volume(ME, 40, announce=announce)

    assert seen == []


async def test_a_passed_vote_whose_effect_fails_tells_nobody():
    world, seen = listening(people=1, requester=2)
    world.player.track_end = AsyncMock(side_effect=RuntimeError("nó fora"))

    with pytest.raises(RuntimeError, match="nó fora"):
        await world.do.vote_skip(ME)

    assert seen == []


@pytest.mark.parametrize("now", [False, True])
async def test_a_request_whose_answer_failed_still_tells_the_song_that_plays(now):
    world, seen = listening(staff={1})

    with pytest.raises(RuntimeError):
        await world.service.enqueue(
            ME, [song("nova")], now=now, announce=AsyncMock(side_effect=RuntimeError("Discord fora"))
        )

    assert len(seen) == 1
