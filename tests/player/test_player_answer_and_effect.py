"""O que muda entre a leitura, a resposta e o efeito: o que a pessoa viu vale depois de cada espera, a promoção segue o efeito, e a
resposta sai antes do que é lento."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import disnake
import pytest

from empiremuse.cogs.music import Music
from empiremuse.cogs.player_resume import PlayerSession
from empiremuse.music_cog.player_control import refusal
from empiremuse.player.results import Actor
from empiremuse.serialization.session import MAX_DJ
from empiremuse.utils.music import checks
from empiremuse.utils.music.interactions.player_views import QueueInteraction
from empiremuse.utils.radio.jukebox_radio import JukeboxRadio
from tests.player.test_player_outside_service import ask, click, press_play, queue_world
from tests.player.test_player_service import ME, kind
from tests.support.player_world import World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical, pytest.mark.regression]


def set_on(world, **state):
    for name, value in state.items():
        setattr(world.player, name, value)


WHILE_READING = {
    "song": (lambda w: set_on(w, current=song("outra", 2)), "refused:track_changed"),
    "no_song": (lambda w: set_on(w, current=None), "refused:nothing_playing"),
    "queue": (lambda w: w.player.queue.append(song("nova", 2)), "refused:queue_changed"),
    "loading": (lambda w: set_on(w, locked=True), "refused:busy:loading"),
    "left": (lambda w: w.leave(1), "refused:other_call"),
}


@pytest.mark.parametrize("change", list(WHILE_READING))
async def test_what_changed_while_the_server_was_read_refuses_the_action(change):
    world = World(people=2, requester=2, dj_role={1}, queue=[song("b", 2), song("c", 2)])
    happen, answer = WHILE_READING[change]

    async def read(*_, **__):
        happen(world)
        return {"djroles": ["777"]}

    world.bot.get_data = read
    result = await world.do.queue_jump(ME, "c", expected_queue=world.player.queue.version)
    assert kind(result) == answer and world.player.done == []


@pytest.mark.parametrize("current", ["atual", None], ids=["playing", "empty_player"])
@pytest.mark.parametrize(("dj", "answer"), [(False, "refused:queue_changed:vote_needed"), (True, "done")])
async def test_a_song_of_another_person_added_during_the_answer_asks_for_a_stop_vote(dj, answer, current):
    world = World(people=2, current=current, requester=1, dj_role={1} if dj else ())

    async def announce(_):
        world.player.queue.append(song("de outra pessoa", 2))

    result = await world.do.stop(ME, announce=announce)
    assert kind(result) == answer and world.player.done == (["destroy"] if dj else [])
    assert world.player.dj == set()
    if not dj:
        assert refusal(world.player.tr, result).text == world.player.tr("player.control.stop_needs_vote")


async def test_the_list_of_named_djs_stops_at_what_the_saved_session_takes():
    world = World(people=3, staff={1})
    world.player.named_dj.update(range(1000, 1000 + MAX_DJ - 1))
    assert kind(await world.service.name_dj(ME, 3, add=True)) == "done"
    result = await world.service.name_dj(ME, 2, add=True)
    assert kind(result) == "refused:unchanged:dj_limit" and len(world.player.named_dj) == MAX_DJ
    assert str(MAX_DJ) in refusal(world.player.tr, result).text


@pytest.mark.parametrize("add", [True, False])
async def test_a_change_in_the_named_djs_is_saved_at_once(add):
    world = World(people=3, staff={1})
    world.player.named_dj |= set() if add else {3}
    saved, cog = [], PlayerSession.__new__(PlayerSession)
    cog.save_info = AsyncMock(side_effect=lambda player: saved.append(set(player.named_dj)))
    await world.service.name_dj(ME, 3, add=add)
    (event, player) = world.bot.dispatch.call_args.args
    listeners = dict(cog.get_listeners())
    await listeners[f"on_{event}"](player)
    assert saved == [{3} if add else set()]


@pytest.mark.parametrize("effect_fails", [False, True])
async def test_the_promotion_follows_the_effect_even_when_the_answer_fails(effect_fails):
    world = World(people=2, requester=2)
    if effect_fails:
        world.player.set_pause = AsyncMock(side_effect=ValueError)
    with pytest.raises(ValueError if effect_fails else ConnectionError):
        await world.do.pause(ME, announce=AsyncMock(side_effect=ConnectionError))
    assert world.player.dj == (set() if effect_fails else {1}) and world.player.paused is not effect_fails


async def test_who_turned_the_restricted_mode_on_is_a_dj_even_when_the_answer_fails():
    world = World(people=2, requester=2)
    inter, cog = click(world, 1, disnake.ApplicationCommandInteraction), world.cog(Music)
    cog.interaction_message = AsyncMock(side_effect=ConnectionError)
    await ask(world, inter, by_command=True)
    with pytest.raises(ConnectionError):
        await Music.restrict_mode.callback(cog, inter)
    assert world.player.restrict_mode is True and world.player.dj == {1}


async def test_the_move_window_answers_before_the_dj_notice(monkeypatch):
    world, order = queue_world(), []
    view = QueueInteraction.__new__(QueueInteraction)
    view.bot, view.user, view.current_track = world.bot, NS(guild=world.guild), world.player.queue[0]
    view.current_page, view.max_page, view.message, view.embed = 0, 0, object(), None
    view.update_pages, view.update_embed = lambda reset_page: None, lambda: None
    world.bot.get_slash_command = {"move": NS(checks=[], _buckets=NS(_cooldown=None))}.get
    inter = click(world, 1, disnake.ModalInteraction, text_values={"queue_move_position": "2"})
    inter.data = NS(custom_id="queue_move_modal")
    inter.response.edit_message = AsyncMock(side_effect=lambda **_: order.append("answer"))
    monkeypatch.setattr(checks, "post_dj_added", AsyncMock(side_effect=lambda *_: order.append("notice")))
    await ask(world, inter, by_command=True)
    await view.modal_handler(inter)
    assert order == ["answer", "notice"] and [t.unique_id for t in world.player.queue] == ["b", "a"]


async def test_playing_again_from_the_queue_list_answers_before_reading_the_server():
    world, order = World(people=2, requester=1), []
    inter = click(world, 1)
    inter.response.defer = AsyncMock(side_effect=lambda **_: order.append("answer"))
    world.bot.get_data = AsyncMock(side_effect=lambda *_, **__: order.append("read") or {"djroles": []})
    assert await press_play(world, inter) is None
    assert order[0] == "answer" and order.count("answer") == 1 and world.player.done == [("seek", 0)]


@pytest.mark.parametrize("leaves", [True, False])
async def test_who_left_while_the_radio_was_busy_does_not_stop_it(leaves):
    world = World(people=2, dj_role={1}, radio_mode=object(), radio_lock=asyncio.Lock())
    world.player.played.append(song("antes", 2))
    jukebox = world.pool.radio.jukebox = JukeboxRadio.__new__(JukeboxRadio)

    async def stop_radio(player):
        player.done.append("radio_off")
        player.radio_mode = player.current = None

    jukebox._leave_and_stop = stop_radio
    async with world.player.radio_lock:
        back = asyncio.ensure_future(world.do.back(Actor(1, guild_id=1), leave_radio=True))
        while not world.player.radio_lock._waiters:
            await asyncio.sleep(0)
        if leaves:
            world.leave(1)
    result = await back
    assert kind(result) == ("refused:other_call" if leaves else "done")
    assert world.player.done == ([] if leaves else ["radio_off", "next"])
