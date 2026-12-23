"""A rádio ao vivo no lugar de uma música (núcleo 4b) e ``radio_play``/``radio_leave`` do serviço: a mesma porta do "Tocar na minha call"."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from empiremuse.player.radio_ops import CODES, radio_refusal
from empiremuse.player.results import Actor, Done, Refused, Voted
from empiremuse.player.service import PlayerControlService
from empiremuse.player.track_queue import TrackQueue
from empiremuse.rules.radio_mode import PlayerState, Target, over_songs, quorum
from empiremuse.utils.radio import live_play
from empiremuse.utils.radio.directory import DirectoryError
from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused
from tests.cogs.test_jukebox_radio_mode import OTHER, UUID, World, member
from tests.player.test_player_service import kind
from tests.support.player_world import World as CallWorld

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

ME = Actor(10, guild_id=1)


def radio_world(monkeypatch, people=3, *, who="nobody", restrict=False, current="música"):
    """A pessoa 10 pede como ``who``, numa call com ``people`` pessoas que ouve uma música."""
    world = World(monkeypatch, humans=people)
    world.channel.voice_states = {uid: m.voice for uid, m in world.members.items()}
    world.guild.get_channel = lambda cid: world.channel
    world.members[10].guild_permissions.administrator = who == "staff"
    player = world.player(current=current, creator=10 if who == "creator" else 99, restrict=restrict)
    player.queue, player.named_dj = TrackQueue([], epoch=1), {10} if who == "named" else set()
    player.dj = {10} if who == "self_promoted" else set()
    world.pool.radio = NS(jukebox=world.radio)
    world.pool.player_control = PlayerControlService(world.pool, now=lambda: 0.0)
    return world, player


async def by_button(world, uuid=UUID):
    try:
        key, _ = await world.radio.request_live(world.inter(world.members[10]), uuid)
    except RadioRefused as refused:
        return kind(radio_refusal(refused))
    return {"jukebox.radio.started": "done", "jukebox.radio.vote.opened": "vote"}[key]


async def by_service(world, uuid=UUID):
    return kind(await world.pool.player_control.radio_play(ME, uuid))


RESTRICTED = "refused:forbidden:restricted"
OVER_A_SONG = [
    ("staff", "done", "done"),
    ("named", "done", "done"),
    ("creator", "vote", RESTRICTED),
    ("self_promoted", "vote", RESTRICTED),
    ("nobody", "vote", RESTRICTED),
]


@pytest.mark.parametrize("ask", [by_button, by_service])
@pytest.mark.parametrize("restrict", [False, True], ids=["free", "restricted"])
@pytest.mark.parametrize(("who", "free", "restricted"), OVER_A_SONG)
async def test_only_a_real_dj_puts_a_radio_in_the_place_of_a_song(monkeypatch, who, free, restricted, restrict, ask):
    world, player = radio_world(monkeypatch, who=who, restrict=restrict)
    answer = await ask(world)
    assert answer == (restricted if restrict else free)
    assert (player.radio_mode is not None) is (answer == "done") and (player.radio_vote is not None) is (
        answer == "vote"
    )
    assert player.current != "música" or answer != "done"


@pytest.mark.regression
async def test_the_radio_that_started_answers_with_its_song(monkeypatch):
    """Quem recebe a resposta usa ``track_id`` como a música que viu na próxima ação."""
    world, player = radio_world(monkeypatch, current=None)
    world.radio._open = AsyncMock(side_effect=lambda *_: setattr(player, "current", NS(unique_id="ao vivo")))
    assert (await world.pool.player_control.radio_play(ME, UUID)).track_id == "ao vivo"


@pytest.mark.parametrize("ask", [by_button, by_service])
async def test_from_radio_to_radio_who_started_the_player_still_decides(monkeypatch, ask):
    world, player = radio_world(monkeypatch, who="creator", current=None)
    assert await ask(world) == "done"
    world.clock.t += 60
    assert await ask(world, OTHER) == "done" and player.radio_mode.uuid == OTHER


@pytest.mark.parametrize(("over", "needed"), [("song", 5), ("radio", 3)])
async def test_ten_people_need_half_of_the_call_only_over_a_song(monkeypatch, over, needed):
    """``VOTE_SKIP_AMOUNT`` é 3: vale de rádio para rádio, nunca para tirar a música de uma call com 10 pessoas."""
    world, player = radio_world(monkeypatch, 10, current="música" if over == "song" else None)
    if over == "radio":
        await by_service(world, OTHER)
        world.clock.t += 60
    asked = await world.pool.player_control.radio_play(ME, UUID)
    assert (asked.votes, asked.needed, asked.pending) == (1, needed, False)
    nonce = player.radio_vote.nonce
    for voter in range(11, 10 + needed):
        assert player.radio_mode is None or player.radio_mode.uuid == OTHER
        await world.radio.vote_click(world.inter(world.members[voter]), nonce)
    assert player.radio_mode.uuid == UUID and player.radio_vote is None


@pytest.mark.parametrize(
    ("state", "target", "over"),
    [
        (PlayerState(True, False, False), Target.LIVE, True),
        (PlayerState(False, True, False), Target.LIVE, True),  # entre uma música e a próxima
        (PlayerState(True, True, False, station=True), Target.LIVE, True),
        (PlayerState(False, False, False), Target.LIVE, False),
        (PlayerState(True, False, True), Target.LIVE, False),
        (PlayerState(True, True, False), Target.STATION, False),  # a estação espera a música acabar
        (PlayerState(True, False, True), Target.LEAVE, False),
    ],
)
async def test_when_a_radio_takes_the_place_of_songs(state, target, over):
    assert over_songs(state, target) is over


@pytest.mark.parametrize(("humans", "needed"), [(0, 1), (1, 1), (2, 1), (9, 5), (10, 5), (21, 11)])
async def test_without_a_cap_the_vote_needs_half_of_the_call(humans, needed):
    assert quorum(humans, None) == needed


async def test_the_song_that_starts_while_the_server_is_read_counts(monkeypatch):
    world, player = radio_world(monkeypatch, who="creator", current=None)

    async def read(*_, **__):
        player.current = "música"
        return {"djroles": []}

    world.bot.get_data = read
    assert await by_service(world) == "vote" and player.radio_mode is None


@pytest.mark.regression
@pytest.mark.parametrize("ask", [by_button, by_service])
@pytest.mark.parametrize("reading", ["premium", "directory", "server"])
@pytest.mark.parametrize(("who", "answer"), [("nobody", "vote"), ("creator", "vote"), ("staff", "done")])
async def test_songs_that_arrive_while_the_radio_is_checked_follow_the_rule_for_songs(
    monkeypatch, ask, reading, who, answer
):
    """O serviço aceita músicas sob outro lock: a decisão tomada com o player ocioso não descarta as que entraram durante as leituras."""
    world, player = radio_world(monkeypatch, who=who, current=None)
    theirs, reads = object(), []
    owner, name = {
        "premium": (world.hub.premium, "fresh"),
        "directory": (world.hub.directory, "fresh_for_play"),
        "server": (world.bot, "get_data"),
    }[reading]
    read = getattr(owner, name)

    async def slow(*args, **kwargs):
        reads.append(name)
        if len(reads) == (1 if reading == "directory" else 2):  # as primeiras vêm antes do lock e da primeira porta
            player.queue.append(theirs)
        return await read(*args, **kwargs)

    monkeypatch.setattr(owner, name, slow)
    assert await ask(world) == answer
    assert list(player.queue) == ([] if answer == "done" else [theirs])
    assert (player.radio_mode is not None) is (answer == "done")


@pytest.mark.regression
async def test_a_request_during_the_change_to_the_radio_finds_the_radio_on(monkeypatch):
    """Entre o descarte da fila e o áudio há esperas (parar a música, abrir o fluxo): um pedido novo é recusado, não some depois."""
    world, player = radio_world(monkeypatch)
    assert await by_service(world) == "vote"
    seen = []

    async def stop():
        seen.append((player.radio_mode is not None, len(player.queue)))
        player.current = None

    player.stop = stop
    player.queue.append("de outra pessoa")
    world.members[10].guild_permissions.administrator = True
    assert await by_service(world) == "done" and seen == [(True, 0)]


@pytest.mark.regression
@pytest.mark.parametrize("when", ["before", "while_it_passes"])
async def test_songs_that_arrive_after_the_vote_opened_need_half_of_the_call(monkeypatch, when):
    """A votação abriu com o limite de 3 votos, sem músicas a tirar (só uma estação ligada); com músicas na fila ela precisa de metade."""
    world, player = radio_world(monkeypatch, 10, current=None)
    player.station = object()
    asked = await world.pool.player_control.radio_play(ME, UUID)
    assert (asked.votes, asked.needed, asked.pending) == (1, 3, False)
    nonce, premium = player.radio_vote.nonce, world.hub.premium.fresh

    async def song_arrives(*args):
        player.queue.append("de outra pessoa")
        return await premium(*args)

    if when == "before":
        player.queue.append("de outra pessoa")
    else:
        world.hub.premium.fresh = song_arrives
    for voter in (11, 12):
        await world.radio.vote_click(world.inter(world.members[voter]), nonce)
    assert player.radio_mode is None and list(player.queue) == ["de outra pessoa"]
    if when == "before":
        for voter in (13, 14):
            await world.radio.vote_click(world.inter(world.members[voter]), nonce)
        assert player.radio_mode.uuid == UUID


@pytest.mark.regression
@pytest.mark.parametrize("path", ["direct", "vote_passes", "resume", "retry"])
async def test_the_station_is_read_outside_the_radio_lock(monkeypatch, path):
    """O DNS do filtro de IP pode levar segundos: nenhuma leitura que o faz segura o ``radio_lock``."""
    world, player = radio_world(monkeypatch, who="nobody" if path == "vote_passes" else "staff", current=None)
    if path == "vote_passes":
        player.current = "música"
    locked = []
    directory = world.hub.directory
    for name in ("fresh_for_play", "playable"):

        def spy(real):
            async def read(uuid):
                locked.append(player.radio_lock.locked())
                return await real(uuid)

            return read

        setattr(directory, name, spy(getattr(directory, name)))
    if path == "vote_passes":
        assert await by_service(world) == "vote"
        await world.radio.vote_click(world.inter(world.members[11]), player.radio_vote.nonce)
    else:
        assert await by_service(world) == "done"
    if path == "resume":
        await world.radio.resume_live(player)
    elif path == "retry":
        world.radio.on_stream_lost(player)
        for _ in range(20):
            await asyncio.sleep(0)
        world.sleeper.release()
        for _ in range(20):
            await asyncio.sleep(0)
    assert player.radio_mode is not None and locked and not any(locked)
    assert len(locked) == (1 if path == "direct" else 2)


@pytest.mark.regression
@pytest.mark.parametrize("refusal", ["unsafe", "unresolvable"])
async def test_a_station_the_guard_refuses_opens_no_vote(monkeypatch, refusal):
    world, player = radio_world(monkeypatch)
    world.hub.directory.playable = AsyncMock(
        return_value=None, side_effect=DirectoryError("dns") if refusal == "unresolvable" else None
    )
    reason = "unavailable" if refusal == "unresolvable" else "not_found"
    assert await by_service(world) == f"refused:radio_unavailable:{reason}"
    assert player.radio_vote is None and player.current == "música"


@pytest.mark.regression
async def test_a_station_the_guard_refuses_is_refused_before_any_player(monkeypatch):
    world, _ = radio_world(monkeypatch)
    world.hub.directory.playable = AsyncMock(return_value=None)
    with pytest.raises(RadioRefused) as refused:
        await world.radio.find_station(10, UUID)
    assert refused.value.key == "radio.live.not_found"


# ---------------------------------------------------------------------- recusas e saída


@pytest.mark.parametrize("ask", [by_button, by_service])
@pytest.mark.parametrize(
    ("prepare", "answer"),
    [
        (lambda w: setattr(w.hub.premium, "fresh", AsyncMock(return_value=None)), "radio_unavailable:no_premium"),
        (lambda w: setattr(w.hub.manager, "running_in", lambda *_: ["24h"]), "radio_unavailable:has_24h"),
        (lambda w: setattr(w.hub.health, "unavailable", lambda _: True), "radio_unavailable:station_down"),
        (lambda w: w.bot.music.nodes.clear(), "node_unavailable"),
        (lambda w: setattr(w.bot, "gateway_up", lambda _: False), "bot_unavailable"),
    ],
    ids=["premium", "24h", "station", "node", "gateway"],
)
async def test_what_a_radio_needs_is_refused_the_same_by_button_and_service(monkeypatch, prepare, answer, ask):
    world, player = radio_world(monkeypatch, who="staff")
    prepare(world)
    assert await ask(world) == f"refused:{answer}"
    assert player.current == "música" and player.radio_mode is None and world.relay.registered == []


async def test_another_radio_right_after_waits_five_seconds(monkeypatch):
    world, _ = radio_world(monkeypatch, who="staff")
    assert await by_service(world) == "done"
    refused = await world.pool.player_control.radio_play(ME, OTHER)
    assert refused == Refused("cooldown", {"reason": "switch", "retry_after": 5})


@pytest.mark.parametrize(
    ("who", "restrict", "answer"),
    [("creator", True, "done"), ("staff", False, "done"), ("nobody", False, "vote"), ("nobody", True, RESTRICTED)],
)
async def test_leaving_the_radio_follows_its_gate_and_leaves_the_player_idle(monkeypatch, who, restrict, answer):
    world, player = radio_world(monkeypatch, who=who, current=None, restrict=restrict)
    service = world.pool.player_control
    assert kind(await service.radio_leave(ME)) == "refused:unchanged:not_in_radio"
    assert await by_service(world) == "done"
    left = await service.radio_leave(ME)
    assert kind(left) == answer
    assert (player.radio_mode is None) is (answer == "done") and world.idle == ([player] if answer == "done" else [])
    if answer == "vote":
        assert (left.votes, left.needed, left.pending) == (1, 2, False)


@pytest.mark.regression
async def test_leaving_a_radio_that_another_action_already_ended_answers_with_the_song_that_plays():
    world = CallWorld(radio_mode=object())
    world.pool.radio.jukebox = NS(leave=AsyncMock())  # esperou o lock: quando a vez chegou, já tocava uma música
    assert (await world.service.radio_leave(Actor(1, guild_id=1))).track_id == "atual"


@pytest.mark.regression
async def test_a_voter_who_leaves_during_the_checks_no_longer_counts(monkeypatch):
    """A votação sobre músicas nasce sem limite de votos; ela também é contada de novo antes de a rádio começar."""
    world, player = radio_world(monkeypatch, 4)
    assert await by_service(world) == "vote"
    found = world.hub.directory.fresh_for_play.side_effect

    async def leaves(uuid):
        world.channel.members.remove(world.members[11])
        return found(uuid)

    world.hub.directory.fresh_for_play = AsyncMock(side_effect=leaves)
    await world.radio.vote_click(world.inter(world.members[11]), player.radio_vote.nonce)
    assert player.current == "música" and player.radio_mode is None and player.radio_vote is None


@pytest.mark.regression
@pytest.mark.parametrize("change", ["another_radio", "leave"])
async def test_a_cancelled_change_still_ends_the_session_of_the_radio_before(monkeypatch, change):
    world, player = radio_world(monkeypatch, current=None)
    assert await by_service(world) == "done"
    assert kind(await world.pool.player_control.radio_leave(ME)) == "vote"
    stopping, player.radio_switched_at, player.current = asyncio.Event(), None, player.radio_mode.track

    async def stop():
        if not stopping.is_set():  # só a primeira espera: o cancelamento também para o player
            stopping.set()
            await asyncio.Event().wait()

    player.stop = stop
    staff = world.add(member(20, world.channel, admin=True))
    change_radio = {
        "another_radio": lambda: world.radio.play_live(staff, player, OTHER),
        "leave": lambda: world.radio.leave(staff, player),
    }
    task = asyncio.ensure_future(change_radio[change]())
    await stopping.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert world.relay.revoked == ["tok1"]


async def test_every_refusal_of_the_radio_has_a_code():
    assert all(isinstance(radio_refusal(RadioRefused(key)), Refused) for key in CODES)
    assert radio_refusal(RadioRefused("radio.owner.unavailable")).fields == {"reason": "unavailable"}


# ---------------------------------------------------------------------- sem player: traz o bot


def empty_call(monkeypatch, *, refuses=None):
    world = CallWorld(people=2)
    world.without_player()
    monkeypatch.setattr(live_play, "local_node", lambda bot: "LOCAL")
    check = AsyncMock(side_effect=RadioRefused(refuses) if refuses else None)
    play = AsyncMock(return_value=("jukebox.radio.started", {"station": "Rádio Boa"}))
    world.pool.radio.jukebox = NS(check_live=check, check_dj=AsyncMock(), play_live=play, find_station=AsyncMock())
    return world, play


@pytest.mark.regression
async def test_who_leaves_the_server_while_the_radio_is_checked_is_told_they_are_not_in_the_call(monkeypatch):
    world, play = empty_call(monkeypatch)
    world.pool.radio.jukebox.check_dj = AsyncMock(side_effect=lambda member, *_: member.id)

    async def leaves(*_):
        world.leave(1)
        world.people.pop(1)

    world.pool.radio.jukebox.check_live = leaves
    assert kind(await world.service.radio_play(Actor(1, guild_id=1), UUID)) == "refused:not_in_voice"
    assert world.created == [] and play.await_count == 0


@pytest.mark.parametrize("actor", [Actor(1, guild_id=1), Actor(1)], ids=["guild", "voice_only"])
async def test_a_radio_without_a_player_brings_the_bot(monkeypatch, actor):
    world, play = empty_call(monkeypatch)
    result = await world.service.radio_play(actor, UUID)
    assert isinstance(result, Done) and result.fields == {"station": "Rádio Boa"}
    assert world.player.done == [("connect", 50)]
    play.assert_awaited_once_with(world.people[1], world.player, UUID)


async def test_two_radio_requests_at_once_bring_one_player(monkeypatch):
    world, _ = empty_call(monkeypatch)
    await asyncio.gather(*(world.service.radio_play(Actor(uid, guild_id=1), UUID) for uid in (1, 2)))
    assert len(world.created) == 1


async def test_a_refused_radio_creates_no_player(monkeypatch):
    world, play = empty_call(monkeypatch, refuses="radio.refused.no_premium")
    result = await world.service.radio_play(Actor(1, guild_id=1), UUID)
    assert kind(result) == "refused:radio_unavailable:no_premium" and world.created == []
    play.assert_not_awaited()


@pytest.mark.regression
async def test_a_station_that_does_not_exist_creates_no_player(monkeypatch):
    world, play = empty_call(monkeypatch)
    world.pool.radio.jukebox.find_station.side_effect = RadioRefused("radio.live.not_found")
    result = await world.service.radio_play(Actor(1, guild_id=1), UUID)
    assert kind(result) == "refused:radio_unavailable:not_found" and world.created == []


@pytest.mark.regression
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("when", ["before_joining", "in_the_call"])
async def test_a_refused_radio_removes_the_player_it_brought(monkeypatch, when, shared):
    """Parado e só dele: outro pedido que ainda prepara o mesmo player o mantém."""
    world, play = empty_call(monkeypatch)
    jukebox, refused = world.pool.radio.jukebox, RadioRefused("radio.refused.no_premium")

    async def refuse(*_):
        if shared:
            world.service.preparing.mark(world.player, "outro")
        raise refused

    async def check(*_):
        if world.created and when == "before_joining":
            await refuse()

    jukebox.check_live, play.side_effect = check, refuse
    assert kind(await world.service.radio_play(Actor(1, guild_id=1), UUID)) == "refused:radio_unavailable:no_premium"
    joined = [("connect", 50)] if when == "in_the_call" else []
    assert world.player.done == joined + ([] if shared else ["destroy"])


@pytest.mark.regression
@pytest.mark.parametrize("down", [False, True], ids=["not_found", "directory_down"])
@pytest.mark.parametrize("door", ["direct", "vote", "no_player"])
async def test_a_refused_lookup_counts_for_the_wait_of_who_asked(monkeypatch, door, down):
    world, player = radio_world(monkeypatch, who="staff" if door == "direct" else "nobody")
    lookup = AsyncMock(return_value=None, side_effect=DirectoryError("network") if down else None)
    world.hub.directory.playable = world.hub.directory.fresh_for_play = lookup

    async def ask(uid=10):
        if door != "no_player":
            return kind(await world.pool.player_control.radio_play(Actor(uid, guild_id=1), UUID))
        with pytest.raises(RadioRefused) as refused:
            await world.radio.find_station(uid, UUID)
        return kind(radio_refusal(refused.value))

    answer = f"refused:radio_unavailable:{'unavailable' if down else 'not_found'}"
    assert [await ask(), await ask()] == [answer, "refused:cooldown:switch"] and lookup.await_count == 1
    assert await ask(11) == answer  # a espera é de quem pediu
    world.clock.t += 5
    assert await ask() == answer and lookup.await_count == 3


async def test_a_deafened_person_opens_no_vote(monkeypatch):
    world, player = radio_world(monkeypatch)
    world.members[10] = deaf = member(10, world.channel, deaf=True)
    world.channel.members[0] = deaf
    assert await by_service(world) == "refused:forbidden:not_eligible" and player.radio_vote is None


@pytest.mark.parametrize(
    ("who", "restrict", "expected"),
    [("staff", False, ("yes", None)), ("nobody", False, ("vote", None)), ("nobody", True, ("no", "restricted"))],
)
async def test_radio_access_says_what_radio_play_would_do_without_doing_it(monkeypatch, who, restrict, expected):
    world, player = radio_world(monkeypatch, who=who, restrict=restrict)

    world.radio.hub.premium.get = world.radio.hub.premium.fresh
    assert await world.pool.player_control.radio_access(ME) == expected
    assert player.radio_mode is None and player.radio_vote is None
