"""O que muda na call enquanto uma ação espera o lock ou responde: a conferência antes do efeito, a espera (``on_wait``), a conta de
votos adiada, uma ação por pessoa e as proteções que saíram dos decoradores (palco, YouTube, intervalos)."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import disnake
import pytest

from empiremuse.player import call as player_call
from empiremuse.player.results import Actor, Done, Voted
from empiremuse.player.service import BUCKETS, SPECS
from tests.player.test_player_service import ME, kind
from tests.support.player_world import World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

OTHER = Actor(2, guild_id=1)
ON_SONG = {
    "skip": (),
    "queue_jump": ("c",),
    "back": (),
    "seek": (90_000,),
    "loop": ("current",),
    "pause": (),
    "resume": (),
}
ALL = ON_SONG | {"vote_skip": (), "volume": (50,), "autoplay": (), "stop": ()}


def dj_world(op="", **kw):
    """A pessoa 1 é DJ e a call tem uma música anterior, a atual e três na fila."""
    world = World(people=3, requester=2, queue=[song(uid, 2) for uid in "bcd"], dj_role={1}, **kw)
    world.player.played.append(song("antes", 3))
    world.player.paused = op == "resume"
    return world


# ---------------------------------------------------------------------- durante a resposta


@pytest.mark.parametrize("change", ["song", "left"])
@pytest.mark.parametrize("op", list(ON_SONG))
async def test_what_changed_during_the_answer_stops_the_effect(op, change):
    world = dj_world(op)

    async def announce(_):
        if change == "song":
            world.player.current = song("outra", 2)
        else:
            world.leave(1)

    result = await getattr(world.do, op)(ME, *ON_SONG[op], announce=announce)
    assert kind(result) == ("refused:track_changed" if change == "song" else "refused:other_call")
    assert world.player.done == [] and world.player.loop is False
    assert [track.unique_id for track in world.player.queue] == ["b", "c", "d"]


async def test_the_song_chosen_in_the_queue_may_leave_during_the_answer():
    world = dj_world()

    async def announce(_):
        world.player.queue.popleft()
        world.player.queue.popleft()

    assert kind(await world.do.queue_jump(ME, "c", announce=announce)) == "refused:queue_changed"
    assert world.player.done == []


@pytest.mark.parametrize(("dj", "expected"), [(True, "done"), (False, "refused:track_changed")])
async def test_only_a_dj_stops_the_player_whatever_the_song(dj, expected):
    """Quem pediu tudo para o player pela música que viu; o DJ para o player em si."""
    world = World(people=2, requester=1, dj_role={1} if dj else ())

    async def announce(_):
        world.player.current = song("outra", 2)

    assert kind(await world.do.stop(ME, announce=announce)) == expected
    assert ("destroy" in world.player.done) is dj


async def test_the_result_is_read_after_the_effect_and_serves_the_next_action():
    world = dj_world()
    first = await world.do.skip(ME)
    assert isinstance(first, Done) and first.track_id == "b"
    second = await world.service.queue_jump(ME, "d", expected_track=first.track_id, expected_queue=first.queue_version)
    assert isinstance(second, Done) and second.track_id == "d"


@pytest.mark.parametrize("on", [True, False])
async def test_autoplay_asked_twice_stays_as_asked_and_the_command_toggles(on):
    world = World(people=1, autoplay=not on)
    for _ in range(2):
        assert (await world.service.autoplay(ME, on=on)).fields["autoplay"] is on
    world.now += 60
    assert (await world.service.autoplay(ME)).fields["autoplay"] is not on


@pytest.mark.parametrize("station", [False, True])
async def test_autoplay_stays_as_it_was_when_the_person_leaves_during_the_answer(station):
    world = World(people=2, station=NS(name="Rock") if station else None)
    jukebox = world.pool.radio.jukebox = NS(end_station=AsyncMock(return_value="Rock"))

    async def leaves(result):
        assert result.fields == {"station": "Rock" if station else None, "autoplay": not station}
        world.leave(1)

    assert kind(await world.do.autoplay(ME, announce=leaves)) == "refused:other_call"
    assert world.player.autoplay is False and jukebox.end_station.await_count == 0


# ---------------------------------------------------------------------- esperando o lock


async def test_a_song_that_changes_while_waiting_for_the_lock_is_not_skipped():
    world = dj_world()
    waited = AsyncMock()
    async with world.player.control_lock.hold(0.1):
        pending = asyncio.ensure_future(world.do.skip(ME, on_wait=waited))
        await asyncio.sleep(0)
        waited.assert_awaited_once()  # o lock está ocupado: o cog adia a resposta
        world.player.current = song("outra", 2)
    assert kind(await pending) == "refused:track_changed" and world.player.done == []


@pytest.mark.parametrize("op", list(ALL))
async def test_with_the_lock_free_nobody_waits(op):
    world, waited = dj_world(op), AsyncMock()
    await getattr(world.do, op)(ME, *ALL[op], on_wait=waited)
    waited.assert_not_awaited()


async def test_one_action_per_person_while_the_others_wait_their_turn():
    world = dj_world()
    answers = []

    async def announce(_):
        answers.append(await world.do.volume(ME, 50))
        answers.append(asyncio.ensure_future(world.do.volume(OTHER, 60)))
        await asyncio.sleep(0)

    await world.do.pause(ME, announce=announce)
    assert kind(answers[0]) == "refused:busy:in_flight"
    assert isinstance(await answers[1], Done)
    assert world.player.done == [("pause", True), ("volume", 60)]


# ---------------------------------------------------------------------- a conta de votos adiada


async def leave_with_pending_votes(world):
    """Com 1 de 2 votos, as pessoas 3 e 4 saem enquanto outra pessoa pausa: o voto passa a bastar, mas o lock está ocupado."""
    await world.do.vote_skip(ME)

    async def announce(_):
        world.leave(3)
        world.leave(4)
        await world.service.settle(world.player)
        assert world.player.done == []

    return await world.do.pause(OTHER, announce=announce)


async def test_votes_that_became_enough_during_an_action_count_after_it():
    world = World(people=4, requester=3, queue=[song("b", 3)])
    result = await leave_with_pending_votes(world)
    assert isinstance(result, Done) and result.track_id == "atual"
    assert world.player.done == [("pause", True)]  # quem pausou já tem a resposta; a conta roda na tarefa dela
    await asyncio.gather(*world.service._tasks)
    assert world.player.done == [("pause", True), "track_end", "next"] and world.player.current.unique_id == "b"


async def test_a_failure_in_the_pending_count_is_logged_and_does_not_reach_the_caller(caplog):
    world = World(people=4, requester=3, queue=[song("b", 3)])
    world.player.track_end = AsyncMock(side_effect=RuntimeError("falhou"))
    with caplog.at_level(logging.ERROR):
        assert isinstance(await leave_with_pending_votes(world), Done)
        await asyncio.gather(*world.service._tasks)
    assert "votos" in caplog.text
    assert not world.player.control_lock.busy


# ---------------------------------------------------------------------- palco, YouTube e intervalos


def started(world, monkeypatch, seconds, **state):
    """A música começou há ``seconds`` segundos (o relógio do Discord fica parado)."""
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(disnake.utils, "utcnow", lambda: now)
    world.player.start_time = now - timedelta(seconds=seconds)
    for name, value in state.items():
        setattr(world.player, name, value)


STAGE_LOCKED = {"vote_skip", "skip", "queue_jump", "back", "seek"}


@pytest.mark.parametrize("op", list(ALL))
async def test_the_stage_lock_holds_the_commands_that_change_the_song(op, monkeypatch):
    world = dj_world(op)
    started(world, monkeypatch, 60, stage_title_event=True)  # no palco a trava é de 120 s
    result = await getattr(world.do, op)(ME, *ALL[op])
    assert (kind(result) == "refused:stage_locked") is (op in STAGE_LOCKED)
    if op in STAGE_LOCKED:
        assert world.player.done == [] and not world.player.votes.ballots
        world.bot.is_owner.return_value = True
        assert not kind(await getattr(world.do, op)(ME, *ALL[op])).startswith("refused")


@pytest.mark.parametrize("op", list(ALL))
async def test_the_youtube_wait_holds_only_skip_and_jump(op, monkeypatch):
    world = dj_world(op)
    world.bot.config["YOUTUBE_TRACK_COOLDOWN"] = 30
    started(world, monkeypatch, 10)
    world.player.current.info["sourceName"] = "youtube"
    result = await getattr(world.do, op)(ME, *ALL[op])
    assert (kind(result) == "refused:cooldown:youtube") is (op in {"skip", "queue_jump"})


REPEAT = {
    "end": lambda w, n: w.do.skip(ME),
    "pause": lambda w, n: w.do.pause(ME) if n % 2 == 0 else w.do.resume(ME),
    "seek": lambda w, n: w.do.seek(ME, 10_000 + n),
    "loop": lambda w, n: w.do.loop(ME, ("current", "queue", "off")[n % 3]),
    "autoplay": lambda w, n: w.do.autoplay(ME),
    "queue": lambda w, n: w.do.queue_shuffle(ME),
    "enqueue": lambda w, n: w.do.enqueue(ME, [song(f"nova{n}")]),
}


@pytest.mark.parametrize("bucket", list(BUCKETS))
async def test_each_interval_holds_the_next_action_until_it_ends(bucket):
    rate, per = BUCKETS[bucket]
    world = dj_world()
    world.player.queue.extend(song(f"fim{n}", 2) for n in range(3))
    for n in range(rate):
        assert isinstance(await REPEAT[bucket](world, n), Done)
    held = await REPEAT[bucket](world, rate)
    assert kind(held) == "refused:cooldown" and held.fields["retry_after"] == per
    assert set(REPEAT) == {spec.bucket for spec in SPECS.values() if spec.bucket}
    world.now += per
    assert isinstance(await REPEAT[bucket](world, rate), Done)


async def test_the_queue_interval_is_one_for_the_whole_server():
    world = World(people=2, requester=1, dj_role={1, 2}, queue=[song(f"q{n}", 1) for n in range(4)])
    assert isinstance(await world.do.queue_shuffle(ME), Done)
    assert isinstance(await world.do.queue_clear(Actor(2, guild_id=1)), Done)
    assert (
        kind(await world.do.queue_clear(ME, track_ids=["q1"])) != "refused:cooldown"
    )  # recusada antes: a fila está vazia
    world.player.queue.extend(song(f"n{n}", 1) for n in range(3))
    assert kind(await world.do.queue_shuffle(ME)) == "refused:cooldown"


async def test_ended_intervals_are_not_kept():
    world = dj_world()
    for uid in (1, 2, 3):
        await world.do.autoplay(Actor(uid, guild_id=1))
    assert len(world.service._buckets) == 3
    world.now += 60
    await world.do.pause(ME)
    assert [key[0] for key in world.service._buckets] == ["pause"]


async def test_a_refused_action_does_not_spend_the_interval():
    world = dj_world()
    for _ in range(5):
        assert kind(await world.do.skip(ME, expected_track="outra")) == "refused:track_changed"
    assert isinstance(await world.do.skip(ME), Done)


async def test_a_song_that_ends_while_the_server_is_read_receives_no_vote():
    world = World(people=3, requester=2, queue=[song("b", 2)])

    async def is_owner(_):
        world.player.current = song("outra", 2)
        return False

    world.bot.is_owner = is_owner
    assert kind(await world.do.vote_skip(ME)) == "refused:track_changed"
    assert not world.player.votes.ballots


async def test_a_vote_answered_with_the_player_already_closed_is_only_a_vote():
    world = World(people=1, requester=2)

    async def announce(_):
        await world.player.destroy()
        await world.player.closing

    assert isinstance(await world.do.vote_skip(ME, announce=announce), Voted)
    assert world.player.done == ["destroy"]


@pytest.mark.parametrize("bot_in_call", [True, False], ids=["acting", "bringing"])
async def test_a_slow_settings_read_refuses_the_request_and_frees_the_player(bot_in_call, monkeypatch):
    world = dj_world()
    if not bot_in_call:
        world.without_player()
    works = world.bot.get_data
    monkeypatch.setattr(player_call, "GUILD_DATA_DEADLINE_S", 0)

    async def hangs(*_, **__):
        await asyncio.Event().wait()

    world.bot.get_data = hangs

    refused = await world.do.enqueue(ME, [song("x")])
    monkeypatch.undo()
    world.bot.get_data = works

    assert kind(refused) == "refused:bot_unavailable"
    assert bot_in_call or world.created == []
    assert isinstance(await world.do.enqueue(ME, [song("x")]), Done)
