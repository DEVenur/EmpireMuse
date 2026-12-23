"""Um pedido recusado só desfaz o player que ele mesmo criou, parado e sem outro pedido: pelo serviço, pelos comandos e pelos botões."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from empiremuse.cogs import legacy_cmds
from empiremuse.cogs.music import Music
from empiremuse.music_cog import jukebox_messages, player_controller
from empiremuse.player import preparing
from empiremuse.player.preparing import PREPARING_S
from empiremuse.player.results import Actor, Done
from empiremuse.utils.others import PlayerControls
from empiremuse.utils.radio import jukebox_radio, live_play
from empiremuse.utils.radio.jukebox_errors import Refused as RadioRefused
from empiremuse.utils.radio.jukebox_radio import JukeboxRadio
from tests.cogs.test_jukebox_radio_mode import UUID, settle
from tests.player.test_player_enqueue import made_by_a_command, new
from tests.player.test_player_service import kind
from tests.support.player_world import Player, World

pytestmark = [pytest.mark.asyncio, pytest.mark.critical, pytest.mark.regression]

STATION = "g:rock"


def world_with_buttons(monkeypatch):
    """Sem player: o ``create_player`` dos comandos e os botões de rádio de verdade; só a estação e o começo dela são dublês."""
    world = World(people=2)
    build = world.without_player().build_player
    music = world.cog(Music)
    music.build_player = build

    async def do_connect(inter, **_):
        await world.player.connect(50)

    music.do_connect, music.get_best_node = do_connect, AsyncMock(return_value=NS())
    world.bot.get_cog, world.music = lambda name: music, music
    for module in (live_play, jukebox_radio):
        monkeypatch.setattr(module, "local_node", lambda bot: "LOCAL")
    jukebox = world.pool.radio.jukebox = JukeboxRadio(world.pool, NS(), clock=lambda: 0.0, wall=lambda: 0.0)
    for name in ("check_live", "find_station", "_station_checks"):
        setattr(jukebox, name, AsyncMock())
    jukebox._station_of = AsyncMock(return_value=NS(id=STATION, kind="genre", source="rock"))
    jukebox._station_decision, jukebox.station_name = AsyncMock(return_value=(None, None)), lambda *_: "Rock"
    jukebox._start_station = AsyncMock(return_value=False)
    monkeypatch.setattr(Player, "radio_lock", asyncio.Lock(), raising=False)
    return world, jukebox


async def by_service(world, uid):
    return kind(await world.service.radio_play(Actor(uid, guild_id=1), UUID))


async def by_live_button(world, uid):
    return (await world.pool.radio.jukebox.request_live(world.inter(uid, id=uid), UUID))[0]


async def by_station_button(world, uid):
    return (await world.pool.radio.jukebox.request_station(world.inter(uid, id=uid), STATION))[0]


RADIOS = {
    "service": (by_service, "done"),
    "live": (by_live_button, "jukebox.radio.started"),
    "station": (by_station_button, "jukebox.station.started_next"),
}


@pytest.mark.parametrize("creator", ["command", "resumed"])
async def test_a_refused_request_never_removes_a_player_it_did_not_create(creator):
    """O de outro comando (mesmo que a marca dele já não conte) e o que a retomada da sessão criou enquanto o comando lia o servidor."""
    world = World(people=2)
    if creator == "command":
        await made_by_a_command(world)
        world.now += PREPARING_S
    else:
        build, music = world.without_player().build_player, world.cog(Music)

        async def resumed(*args, **kwargs):
            player = await build(*args, **kwargs)
            player._session_resuming = True
            return player

        music.build_player = resumed
        await music.create_player(world.inter(2, id=88), world.bot, world.guild, NS(id=3), guild_data={})
    refused = await world.do.enqueue(Actor(2, "command", 1, 900), new(), replace=True, request=88, connect=AsyncMock())
    assert kind(refused) == "refused:forbidden:not_dj" and world.player.done == []


@pytest.mark.parametrize("second", list(RADIOS))
@pytest.mark.parametrize("first", ["service", "live"])
async def test_a_refused_radio_keeps_the_player_where_another_one_is_starting(monkeypatch, first, second):
    world, jukebox = world_with_buttons(monkeypatch)
    ask, started = RADIOS[second]
    other_is_starting = asyncio.Event()

    async def play_live(member, *_, **__):
        if member.id == 1:
            await other_is_starting.wait()
            raise RadioRefused("radio.live.not_found")
        await start()
        return "jukebox.radio.started", {}

    async def start(*_):
        other_is_starting.set()
        await asyncio.wait({refused})

    jukebox.play_live, jukebox._station_pool = play_live, start
    refused = asyncio.create_task(RADIOS[first][0](world, 1))
    await settle()
    assert world.player.done == [("connect", 50)]
    assert await ask(world, 2) == started
    assert world.player.done == [("connect", 50)] and len(world.created) == 1
    if first == "service":
        assert refused.result() == "refused:radio_unavailable:not_found"
    else:
        assert isinstance(refused.exception(), RadioRefused)


@pytest.mark.parametrize("door", list(RADIOS))
async def test_a_refused_radio_removes_the_player_it_created(monkeypatch, door):
    world, jukebox = world_with_buttons(monkeypatch)
    jukebox.play_live = jukebox._station_pool = AsyncMock(side_effect=RadioRefused("radio.live.not_found"))
    try:
        assert await RADIOS[door][0](world, 1) == "refused:radio_unavailable:not_found"
    except RadioRefused:
        assert door != "service"
    expected = [] if door == "station" else [("connect", 50), "destroy"]
    assert world.player.done == expected and world.bot.music.players == {}


@pytest.mark.parametrize("arrives", ["before_the_removal", "during_the_removal"])
@pytest.mark.parametrize("guild_id", [1, None], ids=["command", "panel"])
async def test_who_waits_to_create_a_player_never_gets_the_one_being_closed(monkeypatch, guild_id, arrives):
    world, jukebox = world_with_buttons(monkeypatch)
    waiting = []

    def ask():
        waiting.append(asyncio.create_task(world.do.enqueue(Actor(2, guild_id=guild_id), new())))

    async def check(*_):
        if world.created:  # o player já nasceu e ainda não entrou na call
            if arrives == "before_the_removal":
                ask()
                await settle()
            raise RadioRefused("radio.refused.no_premium")

    class Closing(Player):
        async def close(self):
            self.is_closing = True
            ask()
            await super().close()

    jukebox.check_live = check
    if arrives == "during_the_removal":
        monkeypatch.setattr("tests.support.player_world.Player", Closing)
    asked = await world.service.radio_play(Actor(1, guild_id=guild_id), UUID)
    assert kind(asked) == "refused:radio_unavailable:no_premium"
    assert isinstance(await waiting[0], Done)
    assert world.player.current.unique_id == "x" and not world.player.is_closing
    assert world.bot.music.players == {1: world.player}


async def cancelled_play(world, monkeypatch):
    music = world.music

    async def ensure(self, state):
        await music.create_player(state.inter, world.bot, world.guild, NS(id=3), guild_data={})
        return True

    async def nothing(self, state):
        return None

    for name in [name for name in dir(Music) if name.startswith("_play_") and name != "_play_command"]:
        if asyncio.iscoroutinefunction(getattr(Music, name)):
            monkeypatch.setattr(Music, name, nothing)
    monkeypatch.setattr(Music, "_play_ensure_player", ensure)
    world.pool.erasure_tombstones = NS(now=lambda: 1.0)
    await Music.play.callback(music, world.inter(1), query="x")


async def failed_embed(world, monkeypatch):
    async def find(cog, req):
        await cog.create_player(req.interaction, world.bot, world.guild, NS(id=3), guild_data={})
        raise RadioRefused("x")

    monkeypatch.setattr(player_controller, "_pc_embed_resolve", AsyncMock(return_value=False))
    monkeypatch.setattr(player_controller, "_pc_embed_find_track", find)
    monkeypatch.setattr(player_controller.asyncio, "sleep", AsyncMock())
    world.music.bot.bot_ready, world.music.bot.is_ready, world.music.bot.dispatch = True, lambda: True, lambda *_: None
    world.music.player_interaction_concurrency = NS(release=AsyncMock())
    await world.music.player_controller(world.inter(1), PlayerControls.embed_enqueue_track)


async def stopped_message(world, monkeypatch):
    async def checks(cog, req):
        await cog.create_player(req.message, world.bot, world.guild, NS(id=3), guild_data={})
        req.stopped = True

    monkeypatch.setattr(jukebox_messages, "_pr_checks", checks)
    message = NS(id=77, guild=world.guild, channel=NS(id=3), author=world.people[1])
    await world.music.parse_jukebox_request(message, NS(id=3), {})


@pytest.mark.parametrize("door", [cancelled_play, failed_embed, stopped_message])
async def test_a_command_that_ends_without_asking_takes_its_player_away(monkeypatch, door):
    world, _ = world_with_buttons(monkeypatch)
    await door(world, monkeypatch)
    assert world.player.done == ["destroy"] and world.bot.music.players == {}


async def test_a_mark_nobody_ended_stops_counting():
    world = World(people=2)
    actor = await made_by_a_command(world)
    world.service.preparing.mark(world.player, "abandonado")
    world.now += PREPARING_S
    world.leave(1)
    assert kind(await world.do.enqueue(actor, new(), request=77, connect=AsyncMock())) == "refused:not_in_voice"
    assert world.player.done == ["destroy"]


@pytest.mark.parametrize("joins", [True, False])
async def test_the_player_of_summon_stays_only_if_it_enters_the_call(monkeypatch, joins):
    world, _ = world_with_buttons(monkeypatch)
    monkeypatch.setattr(legacy_cmds, "can_connect", lambda **_: None)
    world.bot.music.get_best_node, world.bot.loop = lambda: NS(), asyncio.get_running_loop()
    ctx = world.inter(1, message=NS(id=77, add_reaction=AsyncMock()))
    if not joins:
        monkeypatch.setattr(Player, "connect", AsyncMock(side_effect=ConnectionError))
    summon = legacy_cmds.Owner.summon.callback(NS(bot=world.bot), ctx)
    if joins:
        await summon
        assert world.player.done == [("connect", 50), "next"] and world.bot.music.players == {1: world.player}
    else:
        with pytest.raises(ConnectionError):
            await summon
        assert world.player.done == ["destroy"] and world.bot.music.players == {}


SCREENS = {
    "enqueue": lambda world, uid: world.service.enqueue(Actor(uid, "panel"), new()),
    "radio_play": lambda world, uid: world.service.radio_play(Actor(uid, "panel"), UUID),
}


@pytest.mark.parametrize("found", [False, True], ids=["created_by_it", "created_by_another"])
@pytest.mark.parametrize("door", list(SCREENS))
async def test_a_cancelled_request_leaves_nothing_behind(monkeypatch, door, found):
    """O player que ele criou sai; no que outro criou, a marca dele acaba e a recusa do dono volta a desfazê-lo."""
    world, jukebox = world_with_buttons(monkeypatch)
    if found:
        await world.music.create_player(world.inter(1), world.bot, world.guild, NS(id=3), guild_data={})
    read, never = world.bot.get_data, asyncio.Event()

    async def stuck(*args, **kwargs):
        if world.created:
            await never.wait()
        return await read(*args, **kwargs)

    world.bot.get_data = jukebox.check_live = stuck
    request = asyncio.create_task(SCREENS[door](world, 2))
    await settle()
    assert world.created and world.player.done == []
    request.cancel()
    await asyncio.wait({request})
    assert request.cancelled() and world.player.done == ([] if found else ["destroy"])
    if found:
        await world.service.preparing.finish(77, refused=True)
        assert world.player.done == ["destroy"]
    assert world.bot.music.players == {}


@pytest.mark.parametrize("closes", [True, False], ids=["closes_late", "never_closes"])
async def test_a_slow_closing_does_not_hold_the_answer(monkeypatch, closes):
    """Quem espera a vaga ganha um player novo quando o fechamento acaba; no fim do prazo é recusado, sem o que está fechando."""
    world, jukebox = world_with_buttons(monkeypatch)
    end, dying = asyncio.Event(), Player.close

    async def slow(player):
        player.is_closing = True
        await end.wait()
        await dying(player)

    async def check(*_):
        if world.created:
            raise RadioRefused("radio.refused.no_premium")

    monkeypatch.setattr(Player, "close", slow)
    monkeypatch.setattr(preparing, "ANSWER_WAIT_S", 0)
    monkeypatch.setattr(preparing, "CLOSING_WAIT_S", None if closes else 0)
    jukebox.check_live = check
    assert await by_service(world, 1) == "refused:radio_unavailable:no_premium"
    waiting = asyncio.create_task(SCREENS["enqueue"](world, 2))
    await settle()
    assert waiting.done() is not closes and len(world.created) == 1
    end.set()
    assert kind(await waiting) == ("done" if closes else "refused:no_free_bot")
    await settle()
    assert len(world.created) == (2 if closes else 1) and not world.service.preparing._removals


async def test_the_end_of_the_bot_ends_the_removals_that_still_wait(monkeypatch):
    world, jukebox = world_with_buttons(monkeypatch)
    inside, go = asyncio.Event(), asyncio.Event()

    async def refuses(*_, **__):
        inside.set()
        await go.wait()
        raise RadioRefused("radio.live.not_found")

    jukebox.play_live = refuses
    monkeypatch.setattr(preparing, "ANSWER_WAIT_S", 0)
    slot = world.service.creating(1)
    request = asyncio.create_task(by_service(world, 1))
    await asyncio.wait({request, asyncio.create_task(inside.wait())}, return_when=asyncio.FIRST_COMPLETED)
    assert inside.is_set(), request.result()
    await slot.acquire()  # outro pedido ocupa a vaga: a remoção espera por ela
    go.set()
    await request
    removals = set(world.service.preparing._removals)
    world.service.preparing.mark(world.created[0], "tarde", made=True)
    await world.service.aclose()
    assert removals and all(removal.cancelled() for removal in removals)
    slot.release()
    await world.service.preparing.finish("tarde", refused=True)
    assert world.player.done == [("connect", 50)] and not world.service.preparing._removals


async def test_the_end_of_the_bot_leaves_no_recount_behind(monkeypatch):
    world, _ = world_with_buttons(monkeypatch)
    service, player, counting = world.service, world.player, asyncio.Event()

    async def never_ends(_player):
        counting.set()
        await asyncio.Event().wait()

    service._settle_locked = never_ends
    async with service._hold(player):
        await service.settle(player)  # a conta fica para quando o lock ficar livre
    await counting.wait()
    await service.settle(player)  # e outra, para depois dessa
    await service.aclose()
    assert not service._tasks


async def test_a_removal_that_fails_does_not_change_the_answer(monkeypatch, caplog):
    world, jukebox = world_with_buttons(monkeypatch)
    jukebox.play_live = AsyncMock(side_effect=RadioRefused("radio.live.not_found"))
    monkeypatch.setattr(Player, "destroy", AsyncMock(side_effect=RuntimeError("detalhe")))
    assert await by_service(world, 1) == "refused:radio_unavailable:not_found"
    assert "RuntimeError" in caplog.text and "detalhe" not in caplog.text


@pytest.mark.parametrize("plays", [False, True], ids=["creator_refused", "creator_plays"])
@pytest.mark.parametrize("people", [2, 3])
async def test_the_last_refused_request_removes_the_player_its_creator_left_to_it(people, plays):
    """A criação passa de um criador recusado para um dos pedidos que ainda contam com o player; de um que tocou, não passa."""
    world = World(people=people)
    await made_by_a_command(world)
    asks = [Actor(uid, "command", 1, 900) for uid in range(1, people + 1)]
    for actor in asks[1:]:
        await world.cog(Music).create_player(
            world.inter(actor.user_id, id=76 + actor.user_id), world.bot, world.guild, NS(id=3), guild_data={}
        )
    for actor in asks:
        assert world.player.done == (["next"] if plays and actor.user_id > 1 else [])
        stays = plays and actor.user_id == 1
        if not stays:
            world.leave(actor.user_id)
        asked = await world.do.enqueue(actor, new(), request=76 + actor.user_id, connect=AsyncMock())
        assert kind(asked) == ("done" if stays else "refused:not_in_voice")
        world.player.current = None  # a música pode já ter acabado quando o próximo é recusado
    assert world.player.done == (["next"] if plays else ["destroy"]) and len(world.created) == 1


async def test_a_song_asked_on_the_player_of_a_refused_radio_stays(monkeypatch):
    """Quem pede uma música com o player já na call conta com ele: a recusa de quem o criou não o desfaz no meio do pedido."""
    world, jukebox = world_with_buttons(monkeypatch)
    song_asked, read = asyncio.Event(), world.bot.get_data

    async def play_live(*_, **__):
        await song_asked.wait()
        raise RadioRefused("radio.live.not_found")

    async def slow_read(*args, **kwargs):
        song_asked.set()
        await asyncio.wait({radio})
        return await read(*args, **kwargs)

    jukebox.play_live = play_live
    radio = asyncio.create_task(by_service(world, 1))
    await settle()
    assert world.player.done == [("connect", 50)]
    world.bot.get_data = slow_read
    asked = await world.do.enqueue(Actor(2, guild_id=1), new())
    assert radio.result() == "refused:radio_unavailable:not_found" and isinstance(asked, Done)
    assert world.player.done == [("connect", 50), "next"] and world.player.current.unique_id == "x"


async def test_the_creation_goes_to_the_newest_live_mark_not_to_an_abandoned_one():
    world = World(people=2)
    await made_by_a_command(world)
    preparing_ = world.service.preparing
    preparing_.mark(world.player, "abandonado")
    world.now += 60
    preparing_.mark(world.player, "novo")
    await preparing_.finish(77, refused=True)
    assert world.player.done == []
    world.now += PREPARING_S - 60  # a abandonada venceu, a nova ainda vale
    await preparing_.finish("novo", refused=True)
    assert world.player.done == ["destroy"]


async def test_thread_setup_failure_releases_new_player():
    world = World(people=2)
    build, music = world.without_player().build_player, world.cog(Music)

    async def threaded(*args, **kwargs):
        player = await build(*args, **kwargs)
        player.has_thread = True
        return player

    music.build_player = threaded
    music.thread_jukebox = AsyncMock(side_effect=RuntimeError("thread"))
    with pytest.raises(RuntimeError, match="thread"):
        await music.create_player(
            world.inter(1), world.bot, world.guild, NS(id=3), guild_data={}, message_inter=NS(thread=1)
        )
    assert world.player.done == ["destroy"]
