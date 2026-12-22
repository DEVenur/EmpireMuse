"""``PlayerControlService`` numa call falsa: as portas do núcleo 4b, a votação, a regra de DJ e as checagens dentro do lock."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from empiremuse.player import service as service_module
from empiremuse.player.call import resolve_call
from empiremuse.player.results import Actor, Done, Refused, Voted
from empiremuse.serialization.session import MAX_DJ
from tests.support.player_world import BOT_ID, World, song

pytestmark = pytest.mark.asyncio

ME = Actor(1, guild_id=1)


def kind(result):
    if isinstance(result, Refused):
        return f"refused:{result.code}:{result.fields.get('reason', '')}".rstrip(":")
    return "done" if isinstance(result, Done) else "vote"


def world_as(who, **kw):
    """A pessoa 1 age como ``who``; a música atual é da pessoa 2, salvo para quem pediu."""
    roles = {
        "real_dj": {"dj_role": {1}},
        "named": {},
        "requester": {"requester": 1},
        "creator": {},
        "self_promoted": {},
        "nobody": {},
    }[who]
    world = World(
        people=3,
        requester=roles.get("requester", 2),
        queue=[song("b", 2), song("c", 3)],
        dj_role=roles.get("dj_role", ()),
        **kw,
    )
    if who == "named":
        world.player.named_dj.add(1)
    if who == "creator":
        world.player.player_creator = 1
    if who == "self_promoted":
        world.player.dj.add(1)
    return world


DOORS = {
    "real_dj": ("done", "done", "done", "done"),
    "named": ("done", "done", "done", "done"),
    "requester": ("done", "vote", "vote", "refused:forbidden:not_dj"),
    "creator": ("vote", "vote", "vote", "refused:forbidden:not_dj"),
    "self_promoted": ("vote", "vote", "vote", "refused:forbidden:not_dj"),
    "nobody": ("vote", "vote", "vote", "refused:forbidden:not_dj"),
}


@pytest.mark.critical
@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("who", list(DOORS))
async def test_each_door_of_core_4b_by_actor(who, restricted):
    outcomes = []
    for op in ("skip", "back", "stop", "jump"):
        world = world_as(who, restrict_mode=restricted)
        world.player.played.append(song("antes", 3))
        if op == "jump":
            result = await world.do.queue_jump(ME, "c")
        else:
            result = await getattr(world.do, op)(ME)
        outcomes.append(kind(result))
        if kind(result) == "refused:forbidden:not_dj":
            assert world.player.done == [] and [t.unique_id for t in world.player.queue] == ["b", "c"]
    assert tuple(outcomes) == DOORS[who]


@pytest.mark.critical
@pytest.mark.parametrize(("queue_of", "expected"), [((1,), "done"), ((1, 2), "vote"), ((), "done")])
async def test_the_requester_stops_directly_only_without_songs_of_others(queue_of, expected):
    world = World(requester=1, queue=[song(f"q{who}", who) for who in queue_of])
    world.player.queue.append(song("auto", 2, autoplay=True))  # sugestão do autoplay não é de ninguém
    assert kind(await world.do.stop(ME)) == expected
    assert ("destroy" in world.player.done) is (expected == "done")


@pytest.mark.critical
@pytest.mark.parametrize(("who", "expected"), [("dj_role", "done"), ("creator", "vote"), ("nobody", "vote")])
async def test_a_radio_that_is_still_opening_counts_as_playing_for_the_stop(who, expected):
    roles = {"dj_role": {"dj_role": {1}}, "creator": {"player_creator": 1}}.get(who, {})
    world = World(people=3, current=None, queue=[], radio_mode=object(), **roles)
    assert kind(await world.do.stop(ME)) == expected
    assert ("destroy" in world.player.done) is (expected == "done")


@pytest.mark.critical
async def test_the_requester_seeks_inside_their_own_song_in_restricted_mode():
    world = World(requester=1, restrict_mode=True)
    assert kind(await world.do.seek(ME, 60_000)) == "done"
    assert ("seek", 60_000) in world.player.done
    assert kind(await world.do.seek(Actor(2, guild_id=1), 10_000)) == "refused:forbidden:restricted"


@pytest.mark.critical
@pytest.mark.parametrize(("left_s", "expected"), [(29, "vote"), (31, "done")])
async def test_seeking_forward_29_and_31_seconds_from_the_end(left_s, expected):
    world = World(people=3, requester=2)
    result = await world.do.seek(ME, 200_000 - left_s * 1000)
    assert kind(result) == expected
    assert any(isinstance(item, tuple) and item[0] == "seek" for item in world.player.done) is (expected == "done")


@pytest.mark.critical
async def test_back_with_nothing_before_restarts_and_resets_the_three_counts():
    world = World(people=3, requester=2, current="a")
    await world.do.vote_skip(ME)
    await world.do.stop(Actor(3, guild_id=1))
    assert world.player.votes.ballots
    result = await world.do.back(Actor(2, guild_id=1))
    assert isinstance(result, Done) and result.fields["restart"]
    assert ("seek", 0) in world.player.done and not world.player.votes.ballots


@pytest.mark.critical
@pytest.mark.parametrize("deaf", [False, True])
async def test_one_person_alone_passes_with_their_own_vote_deafened_or_not(deaf):
    world = World(people=1, requester=BOT_ID, queue=[song("b")])
    world.join(1, deaf=deaf)
    result = await world.do.vote_skip(ME)
    assert isinstance(result, Voted) and result.passed
    assert world.player.done[:2] == ["track_end", "next"] and world.player.current.unique_id == "b"


@pytest.mark.critical
@pytest.mark.parametrize("action", ["back", "stop"])
async def test_back_and_stop_votes_pass_only_their_own_action(action):
    world = World(people=4, requester=BOT_ID, queue=[song("b")])
    world.player.played.append(song("antes", 3))
    await world.do.vote_skip(ME)
    result = await getattr(world.do, action)(Actor(2, guild_id=1))
    assert isinstance(result, Voted) and not result.passed and world.player.done == []
    result = await getattr(world.do, action)(ME)
    assert isinstance(result, Voted) and result.passed
    assert ("destroy" in world.player.done) is (action == "stop")


@pytest.mark.critical
async def test_voice_changed_while_the_lock_is_held_refuses_the_action():
    world = World(people=3, requester=1, queue=[song("b")])
    async with world.player.control_lock.hold(0.1):
        pending = asyncio.ensure_future(world.do.skip(ME))
        await asyncio.sleep(0)
        world.leave(1)
    assert kind(await pending) == "refused:other_call"
    assert world.player.done == []


@pytest.mark.critical
async def test_a_busy_lock_answers_busy(monkeypatch):
    monkeypatch.setattr(service_module, "LOCK_WAIT_S", 0)
    world = World(requester=1)
    async with world.player.control_lock.hold(0.1):
        assert kind(await world.do.pause(ME)) == "refused:busy:lock"


@pytest.mark.critical
async def test_with_the_gateway_down_people_who_left_stay_cached_but_every_action_is_refused():
    world = World(people=3, requester=1, queue=[song("b")])
    world.gateway = False
    world.guild.me.voice.channel.members.clear()  # gente saiu e o evento não chegou: o cache ainda os mostra em voice_states
    for op in ("skip", "pause", "stop", "vote_skip"):
        assert kind(await getattr(world.do, op)(ME)) == "refused:bot_unavailable"
    assert world.player.done == []


@pytest.mark.critical
async def test_voice_in_another_server_never_reaches_this_player():
    world = World(people=2, requester=1)
    other = World(people=2, requester=1)
    other.bot.user, other.bot.identifier, other.guild.id, other.channel.id = NS(id=901), "b", 2, 60
    other.bot.music.players = {2: other.player}
    other.bot.get_guild = lambda gid: other.guild if gid == 2 else None
    world.pool.get_all_bots = lambda: [world.bot, other.bot]
    assert resolve_call(world.pool, 1, None) == "ambiguous_call"
    world.leave(2)
    assert resolve_call(world.pool, 2, 1) == "not_in_voice"
    assert kind(await world.do.pause(Actor(2, guild_id=1))) == "refused:not_in_voice"


@pytest.mark.critical
async def test_reading_or_a_refused_action_never_changes_the_dj_list():
    world = World(people=3, requester=2)
    resolve_call(world.pool, 1, 1)
    await world.do.queue_jump(ME, "missing")
    await world.do.skip(ME)  # vira voto: não promove
    assert world.player.dj == set()
    result = await world.do.pause(ME)
    assert isinstance(result, Done) and result.dj_granted and world.player.dj == {1}


@pytest.mark.critical
async def test_an_expectation_that_failed_does_nothing():
    world = World(requester=1, queue=[song("b")])
    result = await world.do.skip(ME, expected_track="other")
    assert kind(result) == "refused:track_changed" and result.fields["track_id"] == "atual"
    stale = world.player.queue.version
    world.player.queue.append(song("c"))
    assert kind(await world.do.queue_jump(Actor(1, guild_id=1), "b", expected_queue=stale)) == "refused:queue_changed"
    assert world.player.done == []


@pytest.mark.critical
async def test_the_shared_bucket_counts_skip_jump_and_back_together():
    world = World(people=1, requester=1, queue=[song(str(i)) for i in range(10)], dj_role={1})
    results = [await world.do.skip(ME) for _ in range(6)]
    assert all(isinstance(r, Done) for r in results)
    assert kind(await world.do.back(ME)) == "refused:cooldown"
    world.now += 12
    assert isinstance(await world.do.back(ME), Done)


@pytest.mark.critical
async def test_named_djs_survive_a_restart_and_an_old_session_loads_none(monkeypatch):
    from tests.support.formato_sessao import gravar
    from tests.support.formatos_reais import DJ_A, cog_de_sessoes, jogador_falso
    from tests.support.sessoes import sessao_minima, session

    player = jogador_falso()
    player.named_dj = {DJ_A}
    saved = await gravar(cog_de_sessoes(), player)
    assert session.validate_session(saved | {"_id": saved["_id"]})["named_dj"] == [DJ_A]
    old = sessao_minima()
    old.pop("named_dj", None)
    assert session.validate_session(old)["named_dj"] == []


@pytest.mark.critical
@pytest.mark.parametrize(
    ("who", "expected"),
    [("staff", "done"), ("movers", "done"), ("dj_role", "done")]
    + [(who, "refused:forbidden:not_dj") for who in ("named", "creator", "self_promoted", "nobody")],
)
async def test_who_may_name_djs_and_add_writes_only_the_named_list(who, expected):
    world = World(people=3, **({who: {1}} if who in ("staff", "movers", "dj_role") else {}))
    if who == "named":
        world.player.named_dj.add(1)
    if who == "creator":
        world.player.player_creator = 1
    if who == "self_promoted":
        world.player.dj.add(1)
    result = await world.service.name_dj(ME, 3, add=True)
    assert kind(result) == expected
    assert (3 in world.player.named_dj) is (expected == "done") and 3 not in world.player.dj


@pytest.mark.critical
async def test_remove_dj_takes_the_person_out_of_both_lists():
    world = World(people=3, staff={1})
    world.player.named_dj.add(3)
    world.player.dj.update({2, 3})
    assert isinstance(await world.service.name_dj(ME, 3, add=False), Done)
    assert world.player.named_dj == set() and world.player.dj == {2}
    assert kind(await world.service.name_dj(ME, 3, add=False)) == "refused:unchanged:not_named"


@pytest.mark.regression
async def test_pausing_and_resuming_twice_in_a_row_is_normal_use():
    """Achado ao vivo: dois cliques rápidos no player davam 429; pausar e voltar duas vezes seguidas ainda é uso normal."""
    world = World(people=1, requester=1)
    results = [await action(ME) for action in (world.do.pause, world.do.resume) * 2]
    assert all(isinstance(r, Done) for r in results), [kind(r) for r in results]


@pytest.mark.regression
@pytest.mark.parametrize(("loop", "loops"), [("current", 0), (False, 3)])
async def test_a_skip_that_lost_the_quorum_during_the_answer_keeps_the_repeat(loop, loops):
    world = World(people=3, requester=9)
    world.player.loop, world.player.current.info["extra"]["track_loops"] = loop, loops
    await world.do.vote_skip(ME)

    async def joins(_):
        world.join(4)
        world.join(5)

    result = await world.do.vote_skip(Actor(2, guild_id=1), announce=joins)
    assert isinstance(result, Voted) and not result.passed and world.player.done == []
    assert (world.player.loop, world.player.current.info["extra"]["track_loops"]) == (loop, loops)


@pytest.mark.regression
async def test_promoting_with_a_full_dj_list_drops_who_left_and_stays_within_the_session_limit():
    world = World(people=1, requester=9)
    world.player.dj.update(range(1000, 1000 + MAX_DJ))
    assert (await world.do.pause(ME)).dj_granted
    assert world.player.dj == {1}


@pytest.mark.regression
async def test_failed_promotion_is_not_reported_as_granted(monkeypatch):
    world = World(people=1, requester=9)
    monkeypatch.setattr(service_module, "add_dj", lambda *_: False)
    result = await world.do.pause(ME)
    assert isinstance(result, Done) and not result.dj_granted and not world.player.dj


@pytest.mark.regression
async def test_volume_zero_mutes_under_the_same_dj_rule():
    world = World(people=1, movers={1})

    assert isinstance(await world.do.volume(ME, 0), Done)
    assert world.player.done == [("volume", 0)]


@pytest.mark.regression
@pytest.mark.parametrize("value", [-1, 1, 4, 151])
async def test_volume_between_mute_and_the_minimum_is_still_refused(value):
    world = World(people=1, movers={1})

    result = await world.do.volume(ME, value)

    assert isinstance(result, Refused) and result.code == "out_of_range" and world.player.done == []
