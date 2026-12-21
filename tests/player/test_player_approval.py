"""O DJ aprova as músicas dos outros (``queue_approval``): o pedido espera na memória, por qualquer porta, e só o DJ de verdade o aceita."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import disnake
import pytest

from empiremuse.cogs.music import Music
from empiremuse.music_cog import radio_guard
from empiremuse.player import bring
from empiremuse.player.requests import MAX_PER_PERSON, MAX_PER_PLAYER, REQUEST_TTL_S
from empiremuse.player.results import Actor, Done
from empiremuse.player.snapshot import me_section, read_scene
from empiremuse.player.call import resolve_call
from empiremuse.utils.music import request_ui
from empiremuse.utils.music.errors import GenericError
from empiremuse.utils.radio.jukebox_errors import DJ_ONLY
from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused
from empiremuse.utils.user_ban import UserBans
from tests.cogs.test_jukebox_radio_mode import OTHER as OTHER_STATION
from tests.cogs.test_jukebox_radio_mode import member
from tests.cogs.test_jukebox_station import ROCK, make_world, station_player
from tests.player.test_player_enqueue import ASKED_IN_RADIO, DOORS, confirmed_radio, new
from tests.player.test_player_queue_ops import ME, NOT_DJ, OTHER, queue_of, queue_world
from tests.player.test_player_radio import UUID, by_button, by_service, empty_call, radio_world
from tests.player.test_player_radio import ME as RADIO_ME
from tests.player.test_player_service import kind
from tests.support.live_world import LiveWorld, join_pools, tune
from tests.support.player_world import World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

DJ, THIRD = OTHER, Actor(3, guild_id=1)
GONE = "refused:not_found"


def approving(world):
    """Liga a aprovação no servidor; a pessoa 2 tem o cargo DJ e o prazo só passa quando o teste manda."""
    world.bot.get_data.return_value = {**world.bot.get_data.return_value, "queue_approval": True}
    world.expire = asyncio.Event()

    async def sleep(_):
        await world.expire.wait()

    world.service.sleep = sleep
    return world


def call(people=3, **kw):
    kw.setdefault("queue", [song("a", 1), song("b", 2)])
    return approving(World(people=people, dj_role={2}, **kw))


def pending(world):
    return [(request.user_id, "".join(t.unique_id for t in request.tracks)) for request in world.player.requests.items]


async def ask(world, *uids, actor=ME):
    result = await world.do.enqueue(actor, [song(uid, actor.user_id) for uid in uids or ("x",)])
    assert isinstance(result, Done) and result.fields["placed"] == "request" and result.fields["added"] == 0
    return result.fields["request"]["id"]


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.fixture
def answers(monkeypatch):
    """As respostas "pedido enviado" das portas."""
    said = []

    async def send(_, payload):
        said.append(payload)

    monkeypatch.setattr(radio_guard, "_send", send)
    monkeypatch.setattr(Music, "_play_answer", staticmethod(lambda req: lambda **kw: send(None, kw)))
    return said


# ---------------------------------------------------------------------- cada porta


@pytest.mark.parametrize("door", list(DOORS))
async def test_every_door_leaves_the_request_waiting_for_the_dj(door, answers):
    world = call()
    before = (queue_of(world), world.player.queue.version, world.player.current.unique_id)
    await DOORS[door][0](world)
    assert pending(world) == [(1, "x")]
    assert (queue_of(world), world.player.queue.version, world.player.current.unique_id) == before
    assert (
        world.player.dj == set() and not world.player.logs
    )  # quem só pediu não vira DJ, e o player não diz que entrou
    assert len(answers) == 1 and "Música x" in answers[0]["content"] and len(answers[0]["components"]) == 1


@pytest.mark.parametrize("current", ["atual", None], ids=["song", "no_song"])
@pytest.mark.parametrize("door", list(ASKED_IN_RADIO))
async def test_a_request_that_waits_never_stops_the_radio_nor_asks_about_it(monkeypatch, door, current, answers):
    world = call(current=current, queue=[])
    left = confirmed_radio(world, monkeypatch)
    await ASKED_IN_RADIO[door](world)
    assert left == [] and world.player.radio_mode is not None and pending(world) == [(1, "x")]
    radio_guard._ask.assert_not_awaited()


@pytest.mark.parametrize("who", ["real_dj", "named", "creator", "self_promoted", "requester", "nobody"])
async def test_only_a_real_dj_skips_the_approval_and_approves(who):
    world = approving(queue_world(who))
    world.join(4)
    theirs = await ask(world, "y", actor=Actor(4, guild_id=1))
    result = await world.do.enqueue(ME, new())
    decided = kind(await world.do.request_decide(ME, theirs, True))
    if who in ("real_dj", "named"):
        assert result.fields["placed"] == "queue" and decided == "done" and queue_of(world) == "abcdxy"
    else:
        assert result.fields["placed"] == "request" and decided == NOT_DJ and queue_of(world) == "abcd"


async def test_restricted_mode_and_replace_are_refused_as_before():
    world = call(restrict_mode=True)
    assert kind(await world.do.enqueue(ME, new())) == "refused:forbidden:restricted" and pending(world) == []
    world = call()
    replace = await world.do.enqueue(ME, new(), replace=True, expected_queue=world.player.queue.version)
    assert kind(replace) == NOT_DJ and pending(world) == []


# ---------------------------------------------------------------------- aceitar, recusar, retirar


async def test_an_accepted_request_enters_at_the_end_and_belongs_to_who_asked():
    world = call()
    request = await ask(world, "x", "y")
    result = await world.do.request_decide(DJ, request, True)
    assert (result.fields["added"], result.fields["skipped"]) == (2, 0) and queue_of(world) == "abxy"
    assert {track.requester for track in list(world.player.queue)[2:]} == {1} and world.player.dj == set()
    assert result.queue_version == world.player.queue.version and pending(world) == []


async def test_two_approvals_at_once_add_the_song_once():
    world = call()
    world.player.named_dj |= {3}
    request = await ask(world)
    results = await asyncio.gather(*(world.do.request_decide(actor, request, True) for actor in (DJ, THIRD)))
    assert sorted(map(kind, results)) == ["done", GONE] and queue_of(world) == "abx"


async def test_with_nothing_playing_an_accepted_request_starts(monkeypatch):
    monkeypatch.setattr("empiremuse.player.effects.playback_steps.go_idle", AsyncMock())
    world = call(current=None, queue=[])
    request = await ask(world)
    assert world.player.current is None
    result = await world.do.request_decide(DJ, request, True)
    assert result.track_id == world.player.current.unique_id == "x"


async def test_who_asked_only_takes_back_their_own_request():
    world = call()
    request = await ask(world)
    assert kind(await world.do.request_decide(THIRD, request, False)) == GONE  # nem fica sabendo que existe
    assert kind(await world.do.request_decide(ME, request, True)) == NOT_DJ
    assert pending(world) == [(1, "x")]
    assert kind(await world.do.request_decide(ME, request, False)) == "done" and pending(world) == []
    assert queue_of(world) == "ab"


async def test_the_id_of_another_call_is_not_found():
    here, there = approving(LiveWorld((1, 2), dj_role={2})), approving(LiveWorld((3, 4), guild_id=2, dj_role={4}))
    join_pools(here, there)
    theirs = (await here.service.enqueue(Actor(3), [tune("x", 3)])).fields["request"]["id"]
    assert kind(await here.service.request_decide(Actor(2), theirs, True)) == GONE
    assert kind(await here.service.request_decide(Actor(4), theirs, True)) == "done"


async def test_a_dj_who_lost_the_role_cannot_accept_anymore():
    world = call()
    request = await ask(world)
    world.people[2].roles = []
    assert kind(await world.do.request_decide(DJ, request, True)) == NOT_DJ and queue_of(world) == "ab"


async def test_the_request_of_who_left_hides_until_they_come_back():
    world = call()
    request = await ask(world)
    world.leave(1)
    assert await world.do.requests_for_dj(DJ) == ()
    assert kind(await world.do.request_decide(DJ, request, True)) == GONE and queue_of(world) == "ab"
    world.join(1)
    assert kind(await world.do.request_decide(DJ, request, True)) == "done"


async def test_a_banned_person_is_never_accepted():
    world = call()
    request = await ask(world)
    bans = UserBans.__new__(UserBans)
    bans.is_blocked = lambda user_id: user_id == 1
    world.pool.user_bans = bans
    assert kind(await world.do.request_decide(DJ, request, True)) == GONE and queue_of(world) == "ab"


async def test_a_song_that_entered_by_another_way_keeps_its_place():
    world = call()
    request = await ask(world)
    await world.do.enqueue(DJ, new("x", "z"))
    result = await world.do.request_decide(DJ, request, True)
    assert result.fields["added"] == 0 and queue_of(world) == "abxz" and pending(world) == []


@pytest.mark.parametrize(
    ("block", "answer"),
    [
        (lambda w: w.bot.config.update(QUEUE_MAX_ENTRIES=2), "refused:queue_full"),
        (lambda w: setattr(w.player, "radio_mode", object()), "refused:radio_active:live"),
    ],
    ids=["queue_full", "live_radio"],
)
async def test_what_cannot_enter_now_keeps_waiting(block, answer):
    world = call()
    request = await ask(world)
    block(world)
    assert kind(await world.do.request_decide(DJ, request, True)) == answer and pending(world) == [(1, "x")]


async def test_turning_the_option_off_leaves_the_requests_to_decide():
    world = call()
    request = await ask(world)
    world.bot.get_data.return_value["queue_approval"] = False
    assert (await world.do.enqueue(ME, new("y"))).fields["placed"] == "queue"
    assert kind(await world.do.request_decide(DJ, request, True)) == "done" and queue_of(world) == "abyx"


# ---------------------------------------------------------------------- limites e prazo


async def test_the_limits_per_person_and_per_player():
    world = call(people=9)
    for n in range(MAX_PER_PERSON):
        await ask(world, f"m{n}")
    world.now += 60
    full = await world.do.enqueue(ME, new("mais"))
    assert kind(full) == "refused:queue_full:own_requests" and full.fields["limit"] == MAX_PER_PERSON
    for n in range(MAX_PER_PLAYER - MAX_PER_PERSON):
        await ask(world, f"p{n}", actor=Actor(3 + n // MAX_PER_PERSON, guild_id=1))
    full = await world.do.enqueue(Actor(9, guild_id=1), new("mais"))
    assert kind(full) == "refused:queue_full:requests" and len(world.player.requests.items) == MAX_PER_PLAYER


async def test_what_already_waits_or_is_in_the_queue_is_not_asked_again():
    world = call()
    await ask(world)
    assert kind(await world.do.enqueue(THIRD, new("x"))) == "refused:unchanged:already_requested"
    queued = await world.do.enqueue(THIRD, new("a"))
    assert (queued.fields["placed"], queued.fields["added"]) == ("queue", 0) and pending(world) == [(1, "x")]


async def test_a_request_ends_after_its_time():
    world, changes = call(), []
    request = await ask(world)
    await settle()
    world.service.add_change_listener(lambda: changes.append(1))
    world.now += REQUEST_TTL_S
    assert kind(await world.do.request_decide(DJ, request, True)) == GONE  # também antes de a tarefa acordar
    world.expire.set()
    await settle()
    assert pending(world) == [] and changes and world.player.requests.task.done()


async def test_erasing_the_data_of_a_person_drops_their_requests():
    world = call()
    await ask(world)
    await ask(world, "y", actor=THIRD)
    world.service.forget_user(1)
    assert pending(world) == [(3, "y")]


# ---------------------------------------------------------------------- sem player na call


async def test_a_request_brings_the_bot_and_the_idle_time_runs(monkeypatch):
    world = call()
    world.without_player()
    idle = AsyncMock()
    monkeypatch.setattr("empiremuse.player.effects.playback_steps.go_idle", idle)
    await ask(world)
    assert world.player.done == [("connect", 50)] and pending(world) == [(1, "x")]
    idle.assert_awaited_once_with(world.player)


async def test_a_request_whose_bot_cannot_join_does_not_stay(monkeypatch):
    world = call()
    world.without_player()
    monkeypatch.setattr(bring, "join", AsyncMock(side_effect=GenericError("sem permissão")))
    monkeypatch.setattr("empiremuse.player.enqueue.join", bring.join)
    assert kind(await world.do.enqueue(ME, new())) == "refused:bot_unavailable:join_failed"
    await settle()
    assert world.created[0].requests.items == () and world.bot.music.players == {}


# ---------------------------------------------------------------------- a tela ao vivo


def me_of(world, uid):
    scene = read_scene(resolve_call(world.pool, uid), world.bot.get_data.return_value)
    return me_section(scene, world.people[uid], others_in_queue=True)


async def test_the_dj_sees_every_request_and_the_others_only_their_own():
    world = approving(LiveWorld((1, 2, 3), dj_role={2}))
    await world.service.enqueue(ME, [tune("x", 1), tune("y", 1)])
    seen = {uid: me_of(world, uid) for uid in (1, 2, 3)}
    assert {uid: me["can"]["add"] for uid, me in seen.items()} == {1: "ask", 2: "queue", 3: "ask"}
    assert seen[1]["requests"] == seen[2]["requests"] and seen[3]["requests"] == []
    (request,) = seen[2]["requests"]
    assert request["total"] == 2 and request["track"]["requester"]["id"] == "1" and not request["track"]["has_cover"]


async def test_with_the_option_off_the_screen_gets_what_it_got_before():
    world = LiveWorld((1, 2))
    me = me_of(world, 1)
    assert "requests" not in me and me["can"]["add"] == "queue"


# ---------------------------------------------------------------------- o aviso no Discord


def with_chat(world):
    message = NS(edit=AsyncMock(), delete=AsyncMock(), channel=NS(id=60))
    world.player.text_channel = NS(id=60, send=AsyncMock(return_value=message))
    return message, world.player.text_channel.send


def click_of(world, uid, action, request_id="", values=()):
    inter = world.inter(uid)
    inter.data = NS(custom_id=request_ui.custom_id(action, world.bot.user.id, request_id), values=list(values))
    inter.edit_original_message, inter.followup = AsyncMock(), NS(send=AsyncMock())
    return inter


async def press(world, uid, action, request_id="", values=()):
    """O clique e o que a pessoa lê depois dele."""
    inter = click_of(world, uid, action, request_id, values)
    cog = world.cog(Music)
    cog.bot.dispatch = world.bot.dispatch
    await cog._pending_request_click(inter)
    world.bot.dispatch.assert_not_called()
    return inter


async def test_three_requests_make_one_notice_without_names_or_songs():
    world = call()
    message, send = with_chat(world)
    first = await ask(world, "x")
    await settle()
    for uid in "yz":
        await ask(world, uid)
        await settle()
    send.assert_awaited_once()
    text = str(send.await_args.kwargs["content"])
    assert not any(word in text for word in ("Música", "<@")) and len(send.await_args.kwargs["components"]) == 1
    message.edit.assert_not_awaited()
    for request in (first, *(request.id for request in world.player.requests.items[1:])):
        await world.do.request_decide(DJ, request, False)
    await settle()
    assert message.edit.await_args.kwargs["components"] == []
    world.now += 60
    await ask(world, "w")
    await settle()
    send.assert_awaited_once()  # o mesmo aviso, editado
    assert len(message.edit.await_args.kwargs["components"]) == 1


async def test_the_notice_goes_away_with_the_player():
    world = call()
    message, _ = with_chat(world)
    await ask(world)
    await settle()
    world.service.close_requests(world.player)
    await settle()
    message.delete.assert_awaited_once()
    assert pending(world) == [] and world.player.requests.task.done()


@pytest.mark.parametrize("failure", [disnake.Forbidden(NS(status=403, reason="x"), "x"), RuntimeError("x")])
async def test_a_notice_that_fails_never_loses_the_request(failure):
    world = call()
    world.player.text_channel = NS(id=60, send=AsyncMock(side_effect=failure))
    request = await ask(world)
    await settle()
    assert kind(await world.do.request_decide(DJ, request, True)) == "done"


@pytest.mark.parametrize("action", ["list", "pick", "yes", "no"])
async def test_the_list_and_its_buttons_are_only_for_the_dj(action):
    world = call()
    request = await ask(world)
    inter = await press(world, 3, action, request, [request])
    answer = inter.edit_original_message.await_args.kwargs
    assert "Música x" not in str(answer) and not answer["components"] and not answer["embeds"]
    assert pending(world) == [(1, "x")] and queue_of(world) == "ab"
    if action == "list":  # o aviso é público: a resposta é outra mensagem, só de quem clicou
        inter.response.defer.assert_awaited_once_with(ephemeral=True, with_message=True)


async def test_the_dj_picks_and_accepts_in_the_list():
    world = call()
    request = await ask(world)
    listed = (await press(world, 2, "list")).edit_original_message.await_args.kwargs
    assert "Música x" in listed["embeds"][0].description and len(listed["components"]) == 1
    picked = (await press(world, 2, "pick", values=[request])).edit_original_message.await_args.kwargs
    assert [button.custom_id.split(":")[3] for button in picked["components"][1].children] == ["yes", "no"]
    done = (await press(world, 2, "yes", request)).edit_original_message.await_args.kwargs
    assert "Música x" in done["content"] and done["components"] == [] and queue_of(world) == "abx"


async def test_taking_back_changes_the_answer_only_for_who_may():
    """A resposta do ``/play`` é pública: o clique de outra pessoa não a muda."""
    world = call()
    request = await ask(world)
    stranger = await press(world, 3, "drop", request)
    stranger.edit_original_message.assert_not_awaited()
    assert stranger.followup.send.await_args.kwargs["ephemeral"] is True and pending(world) == [(1, "x")]
    mine = await press(world, 1, "drop", request)
    assert mine.edit_original_message.await_args.kwargs["components"] == [] and pending(world) == []


@pytest.mark.parametrize("raw", ["muse:req:v1:", "muse:req:v1:yes:x:1", "muse:req:v2:yes:1:x", "musicplayer_skip"])
async def test_an_id_that_is_not_ours_is_ignored(raw):
    assert request_ui.parse_click(raw) is None


async def test_the_list_with_every_request_fits_the_discord_limits():
    world = call(people=9)
    for n in range(MAX_PER_PLAYER):
        track = song(f"p{n}", 1)
        track.title = "*_[]" * 60
        await world.do.enqueue(Actor(3 + n // MAX_PER_PERSON, guild_id=1), [track])
    payload = request_ui.list_payload(world.player.tr, world.player.requests.items, 900)
    assert len(payload["embeds"][0].description) <= 4096
    options = payload["components"][0].children[0].options
    assert len(options) == MAX_PER_PLAYER and all(0 < len(option.label) <= 100 for option in options)


# ---------------------------------------------------------------------- rádio ao vivo e estação

REFUSED = "refused:forbidden:not_dj"


def radio_approval(world, on=True):
    world.bot.get_data.return_value = {**world.bot.get_data.return_value, "queue_approval": on}


@pytest.mark.parametrize("ask_radio", [by_button, by_service])
@pytest.mark.parametrize("scene", ["idle", "song", "radio"])
@pytest.mark.parametrize("who", ["creator", "self_promoted", "nobody", "named", "staff"])
async def test_a_live_radio_is_only_for_the_dj(monkeypatch, who, scene, ask_radio):
    world, player = radio_world(monkeypatch, who=who, current="música" if scene == "song" else None)
    if scene == "radio":
        world.members[10].guild_permissions.administrator = True
        assert await by_service(world, OTHER_STATION) == "done"
        world.members[10].guild_permissions.administrator = who == "staff"
        world.clock.t += 60
    radio_approval(world)
    before = (player.current, player.radio_mode)
    answer = await ask_radio(world)
    if who == "named" and scene == "radio":
        assert answer == "vote"  # de rádio para rádio quem decide é a porta de sempre
        await world.radio.vote_click(world.inter(world.members[11]), player.radio_vote.nonce)
        assert player.radio_mode.uuid == UUID
    elif who in ("named", "staff"):
        assert answer == "done" and player.radio_mode.uuid == UUID
    else:
        assert answer == REFUSED and (player.current, player.radio_mode) == before and player.radio_vote is None


@pytest.mark.parametrize("current", [None, "música"], ids=["idle", "song"])
@pytest.mark.parametrize("creator", [10, 99], ids=["creator", "nobody"])
async def test_a_station_is_only_for_the_dj(monkeypatch, creator, current):
    world = make_world(monkeypatch)
    radio_approval(world)
    player = station_player(world, creator=creator, current=current)
    with pytest.raises(RadioRefused) as refused:
        await world.radio.request_station(world.inter(world.members[10]), ROCK)
    assert refused.value.key == DJ_ONLY
    assert player.station is None and player.radio_vote is None and player.current == current
    world.members[10].guild_permissions.administrator = True
    await world.radio.request_station(world.inter(world.members[10]), ROCK)
    assert player.station.ref == ROCK


@pytest.mark.parametrize("target", ["live", "station"])
async def test_a_vote_open_when_the_option_goes_on_starts_nothing(monkeypatch, target):
    if target == "live":
        world, player = radio_world(monkeypatch)
        player.station = None
        assert await by_service(world) == "vote"
    else:
        world = make_world(monkeypatch)
        for uid in (11, 12):
            world.add(member(uid, world.channel))
        player = station_player(world, current="música", queue=[song("a", 11)], creator=99)
        await world.radio.request_station(world.inter(world.members[10]), ROCK)
    radio_approval(world)
    await world.radio.vote_click(world.inter(world.members[11]), player.radio_vote.nonce)
    await settle()
    assert player.radio_mode is None and player.station is None and player.current == "música"
    assert player.radio_vote is None


async def test_a_radio_refused_by_the_service_does_not_bring_the_bot(monkeypatch):
    world, play = empty_call(monkeypatch)
    world.pool.radio.jukebox.check_dj = AsyncMock(side_effect=RadioRefused(DJ_ONLY))
    assert kind(await world.service.radio_play(ME, UUID)) == REFUSED
    assert world.created == [] and play.await_count == 0


@pytest.mark.parametrize("target", ["live", "station"])
async def test_a_refused_radio_does_not_bring_the_bot(monkeypatch, target):
    world = make_world(monkeypatch)
    radio_approval(world)
    world.guild.me.voice, world.radio._create_player = None, AsyncMock()
    ask_for = world.radio.request_live if target == "live" else world.radio.request_station
    with pytest.raises(RadioRefused) as refused:
        await ask_for(world.inter(world.members[10]), UUID if target == "live" else ROCK)
    assert refused.value.key == DJ_ONLY
    world.radio._create_player.assert_not_awaited()


async def test_leaving_the_radio_still_follows_the_vote(monkeypatch):
    world, player = radio_world(monkeypatch, current=None)
    assert await by_service(world) == "done"
    radio_approval(world)
    assert kind(await world.pool.player_control.radio_leave(RADIO_ME)) == "vote" and player.radio_mode is not None
