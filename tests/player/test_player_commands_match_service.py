"""Tabela I1b, linha a linha (PT-08): a mesma pessoa no mesmo estado recebe a mesma resposta pelo comando (com as checagens que ele
ainda tem) e pelo serviço. Dois mundos iguais: num roda o comando, no outro o serviço; a recusa do comando é o erro que a recusa do
serviço vira, e o efeito no player é o mesmo."""

import asyncio
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import disnake
import pytest

from empiremuse.cogs.music import Music
from empiremuse.music_cog import skip as skip_module
from empiremuse.music_cog.controller_buttons import _pc_command_args
from empiremuse.music_cog.player_control import actor_of, refusal
from empiremuse.player.results import Refused
from empiremuse.utils.others import PlayerControls
from tests.support.player_world import World, song

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

NO_FILTERS = dict.fromkeys(("song_name", "song_author", "user", "playlist", "min_duration", "max_duration", "amount"))
NO_FILTERS |= {"duplicates": False, "range_start": 0, "range_end": 0, "absent_members": False}

# operação: (comando com os argumentos que o botão ou a barra mandam, chamada do serviço, ação dos textos de voto)
ROWS = {
    "vote_skip": (
        lambda cog, i: Music.voteskip.callback(cog, i),
        lambda w, a: w.do.vote_skip(a, expected_track="atual"),
        "skip",
    ),
    "skip": (
        lambda cog, i: Music.skip.callback(cog, i, query=None, play_only="no", case_sensitive=False),
        lambda w, a: w.do.skip(a),
        "skip",
    ),
    "queue_jump": (
        lambda cog, i: Music.skip.callback(cog, i, query="c", play_only="no", case_sensitive=False),
        lambda w, a: w.do.queue_jump(a, "c"),
        "skip",
    ),
    "back": (lambda cog, i: Music.back.callback(cog, i), lambda w, a: w.do.back(a), "back"),
    "pause": (lambda cog, i: Music.pause.callback(cog, i), lambda w, a: w.do.pause(a), "skip"),
    "resume": (lambda cog, i: Music.resume.callback(cog, i), lambda w, a: w.do.resume(a), "skip"),
    "seek": (
        lambda cog, i: Music.seek.callback(cog, i, position="3:15"),
        lambda w, a: w.do.seek(a, 195_000),
        "skip",
    ),
    "loop": (
        lambda cog, i: Music.loop_mode.callback(cog, i, mode="current"),
        lambda w, a: w.do.loop(a, "current"),
        "skip",
    ),
    "autoplay": (lambda cog, i: Music.autoplay.callback(cog, i), lambda w, a: w.service.autoplay(a), "skip"),
    "volume": (lambda cog, i: Music.volume.callback(cog, i, value=50), lambda w, a: w.service.volume(a, 50), "skip"),
    "stop": (lambda cog, i: Music.stop.callback(cog, i), lambda w, a: w.do.stop(a), "stop"),
    "queue_remove": (
        lambda cog, i: Music.remove.callback(cog, i, query="Música c", case_sensitive=False),
        lambda w, a: w.do.queue_remove(a, ["c"]),
        "skip",
    ),
    "own_remove": (
        lambda cog, i: Music.remove.callback(cog, i, query="Música d", case_sensitive=False),
        lambda w, a: w.do.queue_remove(a, ["d"]),
        "skip",
    ),
    "queue_move": (
        lambda cog, i: Music.do_move(cog, i, position=1, song_name="Música c"),
        lambda w, a: w.do.queue_move(a, ["c"], position=1),
        "skip",
    ),
    "queue_shuffle": (lambda cog, i: Music.shuffle_.callback(cog, i), lambda w, a: w.do.queue_shuffle(a), "skip"),
    "queue_reverse": (lambda cog, i: Music.reverse.callback(cog, i), lambda w, a: w.do.queue_reverse(a), "skip"),
    "queue_rotate": (
        lambda cog, i: Music.rotate.callback(cog, i, query="Música c", case_sensitive=False),
        lambda w, a: w.do.queue_rotate(a, "c"),
        "skip",
    ),
    "queue_clear": (
        lambda cog, i: Music.clear.callback(cog, i, **NO_FILTERS),
        lambda w, a: w.do.queue_clear(a),
        "skip",
    ),
    "clear_own": (
        lambda cog, i: Music.clear.callback(cog, i, **NO_FILTERS | {"user": NS(id=1, mention="<@1>")}),
        lambda w, a: w.do.queue_clear(a, track_ids=["d"]),
        "skip",
    ),
    "enqueue": (
        lambda cog, i: Music.readd_songs.callback(cog, i),
        lambda w, a: w.do.enqueue(a, list(w.player.played), radio_epoch=0),
        "skip",
    ),
}
COMMANDS = {
    "vote_skip": Music.voteskip,
    "skip": Music.skip,
    "queue_jump": Music.skip,
    "back": Music.back,
    "pause": Music.pause,
    "resume": Music.resume,
    "seek": Music.seek,
    "loop": Music.loop_mode,
    "autoplay": Music.autoplay,
    "volume": Music.volume,
    "stop": Music.stop,
    "queue_remove": Music.remove,
    "own_remove": Music.remove,
    "queue_move": Music.move,
    "queue_shuffle": Music.shuffle_,
    "queue_reverse": Music.reverse,
    "queue_rotate": Music.rotate,
    "queue_clear": Music.clear,
    "clear_own": Music.clear,
    "enqueue": Music.readd_songs,
}


def build(state):
    """A pessoa 1 age; a música atual é da pessoa 2 (salvo ``requester``) e a fila tem músicas das pessoas 2, 3 e 1."""
    world = World(
        people=3,
        requester=1 if state == "requester" else 2,
        queue=[song("b", 2), song("c", 3), song("d", 1)],
        dj_role={1} if state == "real_dj" else (),
        restrict_mode=state == "restricted",
        locked=state == "loading",
        paused=True,
    )
    world.player.played.append(song("antes", 3))
    world.player.node = NS(is_available=True)
    world.bot.loop = NS(create_task=lambda coro: coro.close())
    if state == "other_call":
        world.leave(1)
    if state == "no_song":
        world.player.current = world.player.last_track = None
    if state.startswith("radio"):
        world.player.radio_mode, world.player.restrict_mode = object(), state == "radio_restricted"
        world.pool.radio.jukebox = NS(resume_live=AsyncMock())
    if state == "bot_away":
        world.guild.me.voice = None
    if state in ("stage", "youtube"):
        world.player.start_time = NOW - timedelta(seconds=10)
        world.player.stage_title_event = state == "stage"
        world.bot.config["YOUTUBE_TRACK_COOLDOWN"] = 30
        world.player.current.info["sourceName"] = state
    if state == "bot_down":
        world.gateway = False
    return world


def snapshot(world):
    player = world.player
    return (
        list(player.done),
        player.votes,
        set(player.dj),
        player.paused,
        player.loop,
        player.autoplay,
        [t.unique_id for t in player.queue],
    )


async def by_command(op, world, monkeypatch):
    monkeypatch.setattr(skip_module, "queue_track_index", lambda inter, bot, query, **_: [(1, None)])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())  # a espera do seek antes de atualizar o status
    inter, cog = world.inter(1), world.cog(Music)
    try:
        for check in COMMANDS[op].checks:  # as checagens que o comando ainda tem antes do serviço
            await check(inter)
        await ROWS[op][0](cog, inter)
    except Exception as error:  # noqa: BLE001 - o erro é a resposta que se compara
        return error
    return None


def same_error(got, expected):
    return type(got) is type(expected) and getattr(got, "text", None) == getattr(expected, "text", None)


STATES = ["nobody", "restricted", "requester", "real_dj", "other_call", "bot_down", "loading"]
STATES += ["no_song", "radio", "radio_restricted", "bot_away", "stage", "youtube"]


@pytest.mark.critical
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("op", list(ROWS))
async def test_same_actor_and_state_same_answer_by_command_and_service(op, state, monkeypatch):
    if op == "enqueue" and state.startswith("radio"):
        pytest.skip("o pedido no modo rádio passa antes pela confirmação, que tem os testes dela")
    monkeypatch.setattr(disnake.utils, "utcnow", lambda: NOW)
    monkeypatch.setattr(random, "sample", lambda tracks, size: tracks[::-1])
    command_world, service_world = build(state), build(state)
    error = await by_command(op, command_world, monkeypatch)
    result = await ROWS[op][1](service_world, actor_of(service_world.inter(1)))
    if isinstance(result, Refused):
        expected = refusal(service_world.player.tr, result, action=ROWS[op][2], op=op, inter=service_world.inter(1))
        assert same_error(error, expected), (error, result)
    else:
        assert error is None, (error, result)
    assert snapshot(command_world) == snapshot(service_world)


@pytest.mark.critical
@pytest.mark.parametrize(("queue_of", "expected"), [((1,), "destroy"), ((1, 2), "vote")])
async def test_the_stop_and_leave_button_follows_the_stop_rule(queue_of, expected):
    """ "Parar e sair da call" é o controle ``stop`` do player: vai ao ``/stop`` e segue a regra dele (núcleo 4b)."""
    world = World(people=3, requester=1, queue=[song(f"q{n}", uid) for n, uid in enumerate(queue_of)])
    cog = world.cog(Music)
    cog.bot.get_slash_command = lambda name: {"stop": Music.stop}.get(name)
    req = NS(cmd=None, cmd_kwargs={}, control=PlayerControls.stop, player=world.player)
    _pc_command_args(cog, req)
    assert req.cmd is Music.stop

    button = Mock(spec=disnake.MessageInteraction)
    for name, value in vars(world.inter(1)).items():
        setattr(button, name, value)
    await req.cmd.callback(cog, button, **req.cmd_kwargs)
    assert ("destroy" in world.player.done) is (expected == "destroy")
    assert len(world.player.votes.ballots) == (1 if expected == "vote" else 0)
