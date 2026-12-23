"""As portas das pessoas fora dos comandos do serviço: o "tocar" da lista de fila sobre a música atual, a regra de DJ dos outros comandos
(``check_player_perm``), a promoção só depois da ação aceita e a resposta adiada de quem esperou o lock."""

import asyncio
from contextlib import AsyncExitStack
from copy import copy
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, AsyncMock, Mock, patch

import disnake
import pytest
from disnake.errors import InteractionResponded
from disnake.webhook.async_ import async_context

from empiremuse.cogs.error_handler import ErrorHandler
from empiremuse.cogs.music import Music
from empiremuse.music_cog import radio_guard
from empiremuse.music_cog.player_control import Reply, actor_of, refusal
from empiremuse.player.results import Refused
from empiremuse.serialization.session import MAX_DJ
from empiremuse.utils.music import checks
from empiremuse.utils.music.errors import GenericError, NotDJorStaff, NoVoice
from empiremuse.utils.music.interactions.player_views import QueueInteraction
from empiremuse.utils.others import CustomContext
from tests.player.test_player_commands_match_service import STATES, build, same_error, snapshot
from tests.support.player_world import World, song

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]


def click(world, uid, kind=disnake.MessageInteraction, **extra):
    """O mesmo ``inter`` da call falsa, reconhecido como interação de verdade."""
    inter = Mock(spec=kind)
    for name, value in vars(world.inter(uid, **extra)).items():
        setattr(inter, name, value)
    inter.id = 1000 + uid
    inter.edit_original_response = AsyncMock()
    return inter


# ---------------------------------------------------------------------- o "tocar" da lista de fila


async def press_play(world, inter, seek=Music.seek):
    """O botão com a música que tocava quando a pessoa a escolheu; devolve o erro que o tratador recebe."""
    view = QueueInteraction.__new__(QueueInteraction)
    view.bot, view.user, view.current_track = world.bot, NS(guild=world.guild), song("atual", 2)
    errors = []
    world.bot.get_slash_command = {"seek": seek}.get
    world.bot.get_cog = lambda name: world.cog(Music)
    world.bot.dispatch = lambda event, inter, error: errors.append(error)
    inter.data = NS(custom_id="queue_skip")
    await view.invoke_command(inter)
    return errors[0] if errors else None


@pytest.mark.parametrize("state", [state for state in STATES if state != "no_song"])
async def test_playing_the_current_song_again_from_the_queue_list_answers_like_seek(state, monkeypatch):
    from tests.player.test_player_commands_match_service import NOW

    monkeypatch.setattr(disnake.utils, "utcnow", lambda: NOW)
    button_world, service_world = build(state), build(state)
    error = await press_play(button_world, click(button_world, 1))
    result = await service_world.service.seek(actor_of(click(service_world, 1)), 0, expected_track="atual")
    if isinstance(result, Refused):
        assert same_error(error, refusal(service_world.player.tr, result, inter=service_world.inter(1))), (
            error,
            result,
        )
    else:
        assert error is None and button_world.player.logs
    assert snapshot(button_world) == snapshot(service_world)


async def test_the_queue_list_does_not_restart_a_song_that_took_the_place_of_the_chosen_one():
    world = build("real_dj")

    def ends(_):  # a música acaba enquanto as checagens do comando rodam
        world.player.current = song("outra", 2)
        return True

    seek = NS(checks=[ends], _buckets=NS(_cooldown=None))
    assert "A música mudou" in str(await press_play(world, click(world, 1), seek)) and world.player.done == []


# ---------------------------------------------------------------------- os botões do player


async def press(world, control, meanwhile=lambda: None, *, panel=False):
    """O clique num botão do player; ``meanwhile`` roda enquanto o bot lê a configuração do painel. ``panel``: o botão é o da mensagem do
    painel da Jukebox, que não é a do player. Devolve o erro mostrado."""
    cog, inter, errors = world.cog(Music), click(world, 1), []

    async def panel_config(_):
        meanwhile()
        return NS(message_id=6 if panel else None)

    commands = {name: copy(getattr(Music, name)) for name in ("skip", "pause", "back", "stop")}
    for command in commands.values():
        command.cog = cog
    world.pool.servers = NS(jukebox=NS(get=panel_config, is_panel_bot=AsyncMock(return_value=True)))
    world.player.message = NS(id=5)
    inter.message = NS(id=6) if panel else world.player.message
    world.player.interaction_cooldown = False
    cog.bot = world.bot
    vars(cog.bot).update(is_ready=lambda: True, get_slash_command=commands.get)
    cog.bot.dispatch = lambda event, inter, error: errors.append(error)
    cog.player_interaction_concurrency = NS(acquire=AsyncMock(), release=AsyncMock())
    await cog.player_controller(inter, control)
    return errors[0] if errors else None


@pytest.mark.parametrize("control", ["musicplayer_skip", "musicplayer_pause", "musicplayer_back", "musicplayer_stop"])
async def test_a_button_acts_on_the_song_that_played_when_it_was_pressed(control):
    """Entre o clique e o comando o bot lê a configuração do painel: a música que começou nesse meio não é a que a pessoa viu."""
    world = build("real_dj")
    world.player.paused = False
    error = await press(world, control, meanwhile=lambda: setattr(world.player, "current", song("outra", 2)))
    assert "A música mudou" in str(error) and world.player.done == []


@pytest.mark.parametrize("panel", [False, True], ids=["player_message", "jukebox_panel"])
@pytest.mark.parametrize(
    ("control", "state", "error", "done"),
    [
        ("musicplayer_stop", {}, None, ["destroy"]),
        ("musicplayer_stop", {"in_call": False}, NoVoice, []),
        ("musicplayer_stop", {"restrict_mode": True}, GenericError, []),
        ("musicplayer_pause", {}, GenericError, []),
        ("musicplayer_queue", {}, GenericError, []),
    ],
)
async def test_a_button_pressed_while_the_bot_is_out_of_the_call(control, state, error, done, panel):
    """Só o parar age, com a regra do ``/stop``; os outros botões respondem que o bot está voltando e o player continua."""
    world = World(people=2, requester=2, restrict_mode=state.get("restrict_mode", False))
    world.player.paused = False
    if not state.get("in_call", True):
        world.leave(1)
    world.guild.me.voice = None
    answer = await press(world, control, panel=panel)
    if panel and error is NoVoice:
        error = None  # o painel avisa antes: sem call não há player a escolher
    assert (type(answer) if answer else None) is error and world.player.done == done
    assert ("reconectando" in str(answer)) is (control != "musicplayer_stop")
    assert world.player.dj == set()


@pytest.mark.parametrize("panel", [False, True], ids=["player_message", "jukebox_panel"])
async def test_a_button_reads_the_call_of_the_server_the_bot_sees_now(panel):
    """Um READY novo troca o objeto do servidor: o clique vale para a call de agora, e o servidor antigo não conta."""
    world = build("real_dj")
    world.player.paused = False
    old = world.guild
    world.new_guild()
    for uid in (1, 2):
        world.join(uid)
    old.me.voice = None
    assert await press(world, "musicplayer_pause", panel=panel) is None
    assert world.player.done == [("pause", True)]


# ---------------------------------------------------------------------- a regra de DJ dos outros comandos


def rule_world(who, restricted):
    world = World(people=3, requester=2, restrict_mode=restricted, movers={3} if restricted else ())
    if who == "named":
        world.player.named_dj.add(1)
    if who == "manage_guild":
        world.people[1].guild_permissions.manage_guild = True
    return world


def queue_world():
    return World(people=2, queue=[song("a", 2), song("b", 2)])


async def ask(world, inter=None, **kwargs):
    return await checks.check_player_perm(inter or click(world, 1), world.bot, NS(send=AsyncMock()), **kwargs)


@pytest.mark.parametrize("who", ["named", "manage_guild", "nobody"])
async def test_the_other_commands_follow_the_same_dj_rule_in_restricted_mode(who):
    world = rule_world(who, restricted=True)
    if who == "nobody":
        with pytest.raises(GenericError):
            await ask(world)
    else:
        assert await ask(world) is True
    assert world.player.dj == set()


@pytest.mark.parametrize("by_command", [True, False])
async def test_who_acts_in_a_call_without_a_dj_becomes_one_only_after_the_action(by_command):
    world = rule_world("nobody", restricted=False)
    inter = click(world, 1)
    await ask(world, inter, by_command=by_command)
    assert world.player.dj == set()  # conferir não promove
    await checks.accept_dj(inter, by_command=True)
    assert world.player.dj == ({1} if by_command else set())  # o /play cancelado também termina sem erro
    await checks.accept_dj(inter)
    assert world.player.dj == ({1} if by_command else set())  # cada pedido conta uma vez


async def test_a_prefix_command_and_a_typed_request_are_found_by_their_message():
    world = rule_world("nobody", restricted=False)
    context = Mock(spec=CustomContext, guild=world.guild, author=world.people[1], message=NS(id=77))
    del context.guild_id
    context.guild.id = 1
    await ask(world, context, by_command=True)
    await checks.accept_dj(NS(id=None, message=NS(id=77)), by_command=True)
    assert world.player.dj == {1}


@pytest.mark.parametrize("change", ["another_dj", "new_player"])
async def test_nobody_is_promoted_when_the_call_got_a_dj_or_another_player_meanwhile(change):
    world = rule_world("nobody", restricted=False)
    player, inter = world.player, click(world, 1)
    await ask(world, inter)
    if change == "another_dj":
        player.dj.add(2)
    else:
        world.bot.music.players[1] = NS()
    await checks.accept_dj(inter)
    assert 1 not in player.dj


async def test_the_end_of_a_command_is_what_promotes():
    names = Music.accept_dj_after_command.__cog_listener_names__
    assert set(names) == {"on_slash_command_completion", "on_command_completion"}
    world = rule_world("nobody", restricted=False)
    inter = click(world, 1)
    await ask(world, inter, by_command=True)
    await Music.accept_dj_after_command(world.cog(Music), inter)
    assert world.player.dj == {1}


@pytest.mark.parametrize("moved", [False, True])
async def test_connecting_the_bot_to_the_call_it_is_already_in_promotes_nobody(moved):
    world = World(people=2)
    other = NS(id=51, guild=world.guild, permissions_for=lambda member: NS(connect=True, speak=True))
    target = other if moved else world.channel
    world.channel.permissions_for = lambda member: NS(connect=True, speak=True, move_members=False)
    world.guild.me.guild, world.player.connect = world.guild, AsyncMock()
    world.bot.config["GUILD_DEAFEN_WARN"] = False
    world.bot.get_channel = lambda cid: target
    inter = click(world, 1, disnake.ApplicationCommandInteraction, application_command=NS(name="connect"))
    await ask(world, inter, by_command=True)
    with patch("empiremuse.music_cog.play_entry.can_connect"):
        await Music.connect.callback(world.cog(Music), inter, target)
    await checks.accept_dj(inter, by_command=True)
    assert world.player.dj == ({1} if moved else set())


@pytest.mark.parametrize("confirmed", [False, True])
async def test_a_request_dropped_at_the_radio_confirmation_promotes_nobody(confirmed):
    """Vale para o pedido do embed, o ``/readd`` e o pedido digitado: todos passam por esta confirmação."""
    world, inter = rule_world("nobody", restricted=False), None
    world.player.radio_mode = NS()
    world.pool.radio.jukebox = NS(leave_preview=AsyncMock(return_value=object()), leave_for_music=AsyncMock())
    inter = click(world, 1)
    await ask(world, inter)
    with (
        patch.object(radio_guard, "_ask", AsyncMock(return_value=NS(author=inter.author) if confirmed else None)),
        patch.object(radio_guard, "_close", AsyncMock()),
    ):
        passed = await radio_guard.confirm_leave_radio(world.pool, world.bot, inter, world.player)
        assert (passed is not None) is confirmed
    await checks.accept_dj(inter)
    assert world.player.dj == ({1} if confirmed else set())


async def move_by_modal(world, position, *, defer=None):
    """O número escrito na janela "mover" da lista de fila, com a música ``a`` escolhida; devolve o erro que o tratador recebe."""
    view = QueueInteraction.__new__(QueueInteraction)
    view.bot, view.user, view.current_track = world.bot, NS(guild=world.guild), world.player.queue[0]
    view.current_page, view.max_page, view.message = 0, 0, object()
    view.update_pages, view.update_embed, view.embed = lambda reset_page: None, lambda: None, None
    errors = []
    world.bot.get_slash_command = {"move": NS(checks=[], _buckets=NS(_cooldown=None))}.get
    world.bot.dispatch = lambda event, inter, error: errors.append(error)
    inter = click(world, 1, disnake.ModalInteraction, text_values={"queue_move_position": str(position)})
    inter.data = NS(custom_id="queue_move_modal")
    inter.response.defer, inter.edit_original_message = defer or AsyncMock(), AsyncMock()
    await view.modal_handler(inter)
    return errors[0] if errors else None


@pytest.mark.parametrize(
    ("dj", "position", "error", "order"),
    [(True, 2, None, "ba"), (True, 1, None, "ab"), (True, 0, None, "ab"), (False, 2, NotDJorStaff, "ab")],
    ids=["moves", "already_there", "zero_is_the_first", "not_a_dj"],
)
async def test_the_move_window_of_the_queue_list_follows_the_move_rule(dj, position, error, order):
    world = queue_world()
    world.dj_role, world.people[1].roles = {1}, [NS(id=777)] if dj else []
    answer = await move_by_modal(world, position)
    assert (type(answer) if answer else None) is error
    assert "".join(t.unique_id for t in world.player.queue) == order and world.player.dj == set()


@pytest.mark.regression
async def test_the_move_window_updates_the_list_the_person_sees():
    """A resposta padrão de uma janela é uma mensagem nova e pública; a edição depois dela ia para essa mensagem."""
    adapter, parent = NS(create_interaction_response=AsyncMock()), NS(id=1, token="", _session=None)
    parent.type = disnake.InteractionType.modal_submit
    async_context.set(adapter)
    world = queue_world()
    world.dj_role, world.people[1].roles = {1}, [NS(id=777)]
    assert await move_by_modal(world, 2, defer=disnake.InteractionResponse(parent).defer) is None
    sent = adapter.create_interaction_response.await_args.kwargs["type"]
    assert sent == disnake.InteractionResponseType.deferred_message_update.value


@pytest.mark.regression
@pytest.mark.parametrize("busy", [True, False])
async def test_the_queue_list_shows_the_new_order_also_after_waiting_for_another_action(busy):
    """Quem espera o lock adia a resposta; a lista então é a mensagem original, e não uma segunda resposta."""
    world = queue_world()
    world.dj_role, world.people[1].roles = {1}, [NS(id=777)]
    view = QueueInteraction.__new__(QueueInteraction)
    view.bot, view.user, view.current_track, view.message = world.bot, NS(guild=world.guild), song("b"), object()
    view.update_pages, view.update_embed, view.embed = Mock(), Mock(), None
    cog, errors, inter = world.cog(Music), [], click(world, 1)

    async def rotate(inter, **_):
        await Reply(cog, inter).wait() if busy else None

    world.bot.get_slash_command = {"rotate": Mock(side_effect=rotate, checks=[], _buckets=NS(_cooldown=None))}.get
    world.bot.dispatch = lambda event, inter, error: errors.append(error)
    inter.data, inter.edit_original_message, answered = NS(custom_id="queue_rotate"), AsyncMock(), []
    inter.response = NS(is_done=lambda: bool(answered), defer=AsyncMock(side_effect=lambda **_: answered.append(1)))
    inter.response.edit_message = AsyncMock(side_effect=InteractionResponded(inter) if busy else None)
    await view.invoke_command(inter)
    assert errors == []
    assert (inter.edit_original_message.await_count, inter.response.edit_message.await_count) == (
        (1, 0) if busy else (0, 1)
    )


@pytest.mark.parametrize(("value", "promoted"), [(3, True), (2, False)])
async def test_setting_the_repeats_the_song_already_has_promotes_nobody(value, promoted):
    world = World(people=2, requester=2)
    world.player.current.track_loops = world.player.current.info["extra"]["track_loops"] = 2
    vars(world.player.current).update(thumb="")
    inter = click(world, 1, disnake.ApplicationCommandInteraction)
    await ask(world, inter, by_command=True)
    await Music.loop_amount.callback(world.cog(Music), inter, value=value)
    await checks.accept_dj(inter, by_command=True)
    assert world.player.dj == ({1} if promoted else set())


# ---------------------------------------------------------------------- a resposta adiada


@pytest.mark.parametrize("kind", [disnake.MessageInteraction, disnake.ApplicationCommandInteraction])
@pytest.mark.parametrize("busy", [True, False])
@pytest.mark.parametrize("op", ["pause", "loop_mode", "autoplay", "voteskip", "back"])
async def test_a_command_defers_only_while_another_action_holds_the_player(kind, busy, op):
    args = {"loop_mode": {"mode": "current"}}
    world = World(people=3, requester=1, dj_role={1})
    world.bot.loop = NS(create_task=lambda coro: coro.close())
    world.player.process_rpc = Mock(return_value=NS(close=lambda: None))
    cog, inter, sent = world.cog(Music), click(world, 1, kind), []

    async def say(inter, txt, emoji="", *, defered=False, force=False, **_):
        sent.append((defered, force))

    cog.interaction_message = say
    if busy:
        async with world.player.control_lock.hold(0.1):
            pending = asyncio.ensure_future(getattr(Music, op).callback(cog, inter, **args.get(op, {})))
            await asyncio.sleep(0)
            assert inter.response.defer.await_count == 1
        await pending
    else:
        await getattr(Music, op).callback(cog, inter, **args.get(op, {}))
        inter.response.defer.assert_not_awaited()
    clicked = kind is disnake.MessageInteraction
    assert sent == [(busy, busy and clicked)]  # o clique adiado não redesenha o player sozinho
    if op == "autoplay":  # muda depois da resposta: o botão clicado é redesenhado com o estado novo
        world.player.update_message.assert_awaited_once_with(force=clicked)


@pytest.mark.parametrize("busy", [True, False])
@pytest.mark.parametrize(
    ("op", "args"), [("skip", {"query": None, "play_only": "no", "case_sensitive": False}), ("stop", {})]
)
async def test_an_embed_answer_edits_the_deferred_one_and_never_sends_another(op, args, busy):
    world = World(people=3, requester=1, dj_role={1}, queue=[song("b")])
    inter = click(world, 1, disnake.ApplicationCommandInteraction)
    async with AsyncExitStack() as stack:
        if busy:
            await stack.enter_async_context(world.player.control_lock.hold(0.1))
        pending = asyncio.ensure_future(getattr(Music, op).callback(world.cog(Music), inter, **args))
        await asyncio.sleep(0)
    await pending
    assert (inter.edit_original_response.await_count, inter.send.await_count) == ((1, 0) if busy else (0, 1))


# ---------------------------------------------------------------------- dois bots na mesma call


async def test_the_command_reaches_the_bot_that_answered_it():
    first, second = World(people=1, requester=1), World(people=1, requester=1)
    second.bot.user, second.bot.identifier = NS(id=901), "b"
    bots = [first.bot, second.bot]
    first.pool.get_all_bots = lambda: bots
    cog = first.cog(Music)
    inter = click(second, 1)
    await Music.pause.callback(cog, inter)
    assert (first.player.done, second.player.done) == ([], [("pause", True)])


@pytest.mark.regression
async def test_a_command_promotion_with_a_full_dj_list_drops_who_left():
    world = rule_world("nobody", restricted=False)
    world.player.dj.update(range(1000, 1000 + MAX_DJ))
    inter = click(world, 1)
    await ask(world, inter)
    await checks.accept_dj(inter)
    assert world.player.dj == {1}


async def test_a_dropped_request_promotes_nobody_and_leaves_the_others_waiting():
    world = rule_world("nobody", restricted=False)
    dropped, kept = click(world, 1), click(world, 2)
    await ask(world, dropped)
    await ask(world, kept)
    checks.drop_dj(dropped)
    await checks.accept_dj(dropped)
    assert world.player.dj == set()
    await checks.accept_dj(kept)
    assert world.player.dj == {2}


async def test_accepting_promotes_and_tells_the_call(monkeypatch):
    told = AsyncMock()
    monkeypatch.setattr(checks, "post_dj_added", told)
    world = rule_world("nobody", restricted=False)
    inter = click(world, 1)
    await ask(world, inter)
    await checks.accept_dj(inter)
    assert world.player.dj == {1}
    player, _, user, voice_id = told.await_args.args
    assert (player, user.id, voice_id) == (world.player, 1, world.channel.id)


@pytest.mark.regression
async def test_explicit_zero_survives_a_skip_that_loses_quorum():
    from empiremuse.player.results import Actor, Voted

    world = World(people=3, requester=9)
    world.player.current.info["extra"]["track_loops"] = 3
    world.player.current.thumb = ""
    await world.do.vote_skip(Actor(1, guild_id=1))

    async def change_repeat(_):
        inter = click(world, 1, disnake.ApplicationCommandInteraction)
        await Music.loop_amount.callback(world.cog(Music), inter, value=0)
        world.join(4)
        world.join(5)

    result = await world.do.vote_skip(Actor(2, guild_id=1), announce=change_repeat)
    assert isinstance(result, Voted) and not result.passed
    assert world.player.current.info["extra"]["track_loops"] == 0


@pytest.mark.regression
@pytest.mark.parametrize("original_gone", [False, True])
async def test_refusal_after_public_player_defer_is_a_private_followup(original_gone):
    world = World(people=3, requester=1, dj_role={1})
    inter = click(world, 1, disnake.ApplicationCommandInteraction)
    await Reply(world.cog(Music), inter).wait()
    inter.response.defer.assert_awaited_once_with(ephemeral=False)
    inter.response.is_done = lambda: True
    if original_gone:
        inter.delete_original_response.side_effect = disnake.NotFound(MagicMock(status=404), "Unknown Message")
    deleted_before_send = []

    async def send_private(*args, **kwargs):
        deleted_before_send.append(inter.delete_original_response.await_count)

    inter.followup = NS(send=AsyncMock(side_effect=send_private))
    await ErrorHandler.process_interaction_error(world.cog(ErrorHandler), inter, GenericError("Recusado"))
    inter.edit_original_message.assert_not_awaited()
    inter.delete_original_response.assert_awaited_once()
    assert inter.followup.send.await_args.kwargs["ephemeral"] is True
    assert deleted_before_send == [1]
