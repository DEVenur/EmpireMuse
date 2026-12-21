"""``stop`` e ``back`` por cada porta sem música atual, com o player carregando, no modo rádio e com o bot fora da call; e as votações
que recomeçam quando a música recomeça."""

from types import SimpleNamespace as NS

import pytest

from empiremuse.player.results import Actor
from empiremuse.rules.skip_vote import SongVotes
from tests.player.test_player_service import ME, kind, world_as
from tests.support.player_world import World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

OTHER = Actor(2, guild_id=1)
WHO = ["real_dj", "named", "creator", "self_promoted", "nobody"]


def direct(who):
    return who in ("real_dj", "named")


def without_song(who):
    world = world_as(who)
    world.player.current = world.player.last_track = None
    world.player.played.append(song("antes", 3))
    return world


@pytest.mark.parametrize("loading", [False, True])
@pytest.mark.parametrize("who", WHO)
async def test_stop_without_a_song_follows_its_door_and_the_passed_vote_acts(who, loading):
    world = without_song(who)
    world.player.locked = loading
    assert kind(await world.do.stop(ME)) == ("done" if direct(who) else "vote")
    if not direct(who):
        assert world.player.done == []
        assert (await world.do.stop(OTHER)).passed  # 2 de 3 pessoas
    assert world.player.done == ["destroy"]


@pytest.mark.parametrize("who", WHO)
async def test_back_without_a_song_follows_its_door_and_the_passed_vote_acts(who):
    world = without_song(who)
    assert kind(await world.do.back(ME)) == ("done" if direct(who) else "vote")
    if not direct(who):
        assert world.player.done == []
        assert (await world.do.back(OTHER)).passed
    assert world.player.current.unique_id == "antes" and world.player.done == ["next"]


async def test_back_waits_while_the_player_loads():
    world = without_song("nobody")
    world.player.locked = True
    assert kind(await world.do.back(ME)) == "refused:busy:loading"


@pytest.mark.parametrize("loading", [False, True])
async def test_a_stop_vote_that_passes_when_people_leave_acts_without_a_song(loading):
    world = without_song("nobody")
    await world.do.stop(ME)
    world.player.locked = loading
    world.leave(3)
    await world.service.settle(world.player)
    assert world.player.done == ["destroy"]


@pytest.mark.parametrize(("restricted", "expected"), [(False, "done"), (True, "refused:forbidden:restricted")])
async def test_an_empty_player_is_stopped_under_the_dj_rule(restricted, expected):
    world = World(people=3, current=None, restrict_mode=restricted)
    assert kind(await world.do.stop(ME)) == expected


# ---------------------------------------------------------------------- modo rádio


def radio(who, **state):
    world = world_as(who, radio_mode=object(), **state)
    world.player.played.append(song("antes", 3))

    async def leave(player, still_valid):
        assert still_valid()
        player.done.append("radio_off")
        player.radio_mode = player.current = player.last_track = None

    world.pool.radio.jukebox = NS(leave_for_back=leave)
    return world


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("who", WHO)
async def test_back_in_radio_mode_by_each_door(who, restricted):
    """O DJ confirma antes; os outros votam com a rádio no ar; no modo restrito a porta da rádio recusa quem não é DJ."""
    world = radio(who, restrict_mode=restricted)
    first = await world.do.back(ME)
    assert world.player.done == [] and world.player.radio_mode is not None
    if direct(who):
        assert kind(first) == "refused:radio_confirm_required"
        assert kind(await world.do.back(ME, leave_radio=True)) == "done"
    elif restricted:  # quem começou o player vota também aqui
        assert kind(first) == ("vote" if who == "creator" else "refused:forbidden:restricted")
        assert kind(await world.do.back(OTHER)) == "refused:forbidden:restricted"
        return
    else:
        assert (first.votes, first.needed) == (1, 2) and (await world.do.back(OTHER)).passed
    assert world.player.done == ["radio_off", "next"] and world.player.current.unique_id == "antes"


@pytest.mark.regression
@pytest.mark.parametrize("who", ["real_dj", "nobody"])
@pytest.mark.parametrize("moment", ["answer", "lock"])
async def test_back_never_stops_a_radio_that_took_the_place_of_the_chosen_one(who, moment):
    """Duas rádios ainda sem música carregada têm a mesma música (nenhuma): o que as separa é a época da rádio."""
    world = radio(who)
    player, leave = world.player, world.pool.radio.jukebox.leave_for_back
    player.current = player.last_track = None
    if who == "nobody":
        await world.do.back(OTHER)

    def another_radio():
        player.radio_mode, player.radio_epoch, player.votes = object(), player.radio_epoch + 1, SongVotes()

    async def after_the_lock(player, still_valid):
        if moment == "lock":
            another_radio()
        if still_valid():
            await leave(player, still_valid)

    async def announce(_):
        if moment == "answer":
            another_radio()

    world.pool.radio.jukebox = NS(leave_for_back=after_the_lock)
    result = await world.do.back(ME, leave_radio=True, announce=announce)

    assert player.done == [] and player.radio_mode is not None
    assert kind(result).startswith("vote" if (who, moment) == ("nobody", "answer") else "refused:track_changed")


async def test_a_passed_back_vote_whose_song_is_gone_leaves_the_radio_playing():
    world = radio("nobody")
    await world.do.back(ME)

    async def announce(_):
        world.player.played.clear()
        world.player.queue.clear()

    await world.do.back(OTHER, announce=announce)
    assert world.player.done == [] and world.player.radio_mode is not None and world.player.votes == SongVotes()


# ---------------------------------------------------------------------- o bot fora da call


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("who", ["real_dj", "nobody"])
async def test_stop_with_the_bot_out_of_the_call_follows_the_dj_rule(who, restricted):
    world = world_as(who, restrict_mode=restricted)
    world.guild.me.voice = None
    actor = Actor(1, guild_id=1, bot_id=900)
    result = await world.do.stop(actor)
    allowed = who == "real_dj" or not restricted
    assert kind(result) == ("done" if allowed else "refused:forbidden:restricted")
    assert world.player.done == (["destroy"] if allowed else []) and world.player.dj == set()


async def test_with_the_bot_out_of_the_call_only_stop_acts_and_only_for_who_is_in_a_call():
    world = world_as("real_dj")
    world.guild.me.voice = None
    actor = Actor(1, guild_id=1, bot_id=900)
    assert kind(await world.do.pause(actor)) == "refused:no_player"
    world.leave(1)
    assert kind(await world.do.stop(actor)) == "refused:not_in_voice"
    assert world.player.done == []


# ---------------------------------------------------------------------- recomeçar


@pytest.mark.parametrize("restart", [lambda w: w.do.seek(OTHER, 0), lambda w: w.do.back(OTHER)])
async def test_a_restart_asked_by_a_person_resets_the_three_counts(restart):
    world = World(people=3, requester=2)
    await world.do.vote_skip(ME)
    await world.do.stop(ME)
    await restart(world)
    assert ("seek", 0) in world.player.done and world.player.votes == SongVotes("atual")
    await world.do.vote_skip(ME)
    await world.do.seek(OTHER, 1_000)  # mover a música não é recomeçar
    assert world.player.votes.ballots
