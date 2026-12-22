"""Sincronização segura dos comandos (contrato I9): nunca apaga o comando de entrada da Activity (tipo 4) e nunca marca como feita uma
sincronização que falhou. O disnake é o de verdade; só o HTTP é falso, e responde como o Discord (ids, versão e o 50240)."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import disnake
import pytest
from disnake.ext import commands

from empiremuse.cogs import activity, legacy_cmds
from empiremuse.utils import command_sync
from empiremuse.utils.client import BotCore

pytestmark = pytest.mark.critical

APP_ID = 220
USER_ID = 22
ENTRY_POINT = {
    "id": "900",
    "application_id": str(APP_ID),
    "version": "901",
    "type": 4,
    "name": "Launch",
    "name_localizations": {"pt-BR": "Abrir"},
    "description": "",
    "handler": 2,
    "integration_types": [0],
    "contexts": [0, 1, 2],
    "default_member_permissions": None,
    "default_permission": True,
    "dm_permission": True,
    "nsfw": False,
}
OLD_MARKER = [{"type": 1, "name": "antigo", "description": "Antigo", "options": []}]


def http_error(status, code):
    return disnake.HTTPException(SimpleNamespace(status=status, reason="erro"), {"code": code, "message": "recusado"})


class FakeHTTP:
    """Os comandos publicados por escopo (``None`` = globais). O PUT troca todos e recusa (50240) uma lista sem o tipo 4 existente."""

    def __init__(self, published=None, *, put_error=None, get_error=None, answer=None):
        self.published = {None: list(published or [])}
        self.put_error = put_error
        self.get_error = get_error
        self.answer = answer  # função que estraga a resposta do PUT
        self.puts = []
        self.deletes = []
        self.delete_errors = {}  # por servidor
        self.unreachable = set()  # servidores sem o bot
        self.gets = 0

    def _read(self, scope):
        self.gets += 1
        if self.get_error:
            raise self.get_error
        if scope in self.unreachable:
            raise http_error(403, 50001)
        return copy.deepcopy(self.published.get(scope, []))

    def _write(self, scope, payload):
        self.puts.append((scope, copy.deepcopy(payload)))
        if self.put_error:
            raise self.put_error
        types = [command["type"] for command in payload]
        if any(command["type"] == 4 for command in self.published.get(scope, [])) and 4 not in types:
            raise http_error(400, 50240)
        self.published[scope] = [
            {**command, "id": str(100 + i), "application_id": str(APP_ID), "version": "1"}
            for i, command in enumerate(payload)
        ]
        stored = copy.deepcopy(self.published[scope])
        return self.answer(stored) if self.answer else stored

    async def get_global_commands(self, application_id, *, with_localizations=True):
        await asyncio.sleep(0)  # como a rede: cede a vez, então sem a trava duas sincronizações se cruzam
        assert (application_id, with_localizations) == (APP_ID, True)
        return self._read(None)

    async def bulk_upsert_global_commands(self, application_id, payload):
        await asyncio.sleep(0)
        return self._write(None, payload)

    async def get_guild_commands(self, application_id, guild_id, *, with_localizations=True):
        await asyncio.sleep(0)
        return self._read(guild_id)

    async def bulk_upsert_guild_commands(self, application_id, guild_id, payload):
        await asyncio.sleep(0)
        return self._write(guild_id, payload)

    async def delete_guild_command(self, application_id, guild_id, command_id):
        await asyncio.sleep(0)
        if error := self.delete_errors.get(guild_id):
            raise error
        self.deletes.append((guild_id, command_id))
        self.published[guild_id] = [c for c in self.published[guild_id] if c["id"] != command_id]


class SyncBot(commands.InteractionBot):
    """O bot do disnake, sem rede, com os métodos de sincronização do ``BotCore``."""

    sync_app_commands = BotCore.sync_app_commands
    clear_remote_commands = BotCore.clear_remote_commands
    _clear_remote_commands = BotCore._clear_remote_commands
    start_command_sync = BotCore.start_command_sync
    _sync_commands_at_startup = BotCore._sync_commands_at_startup
    is_reserve = False
    identifier = "TOKEN"
    user = SimpleNamespace(id=USER_ID)
    application_id = APP_ID

    def __init__(self, http, *, test_guilds=None):
        super().__init__(command_sync_flags=commands.CommandSyncFlags.none(), test_guilds=test_guilds)
        self.http = self._connection.http = http
        self._connection.application_id = APP_ID
        self._command_sync_task = self._clear_commands_task = None
        self.pool = SimpleNamespace(wait_main_outcome=self.wait_until_ready)

        @self.slash_command(name="play", description="Tocar")
        @commands.contexts(guild=True)
        async def play(inter, nome: str):
            pass

        @self.slash_command(name="skip", description="Pular", default_member_permissions=32)
        async def skip(inter):
            pass

        @self.user_command(name="Perfil")
        async def perfil(inter):
            pass

    def _schedule_app_command_preparation(self):
        pass  # sem conexão não há o que preparar

    async def wait_until_ready(self):
        return True


@pytest.fixture
def marker(tmp_path, monkeypatch):
    async def inline(function, *args):
        return function(*args)

    monkeypatch.setattr(command_sync.asyncio, "to_thread", inline)  # sem threads: a ordem dos passos é sempre a mesma
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path))
    path = tmp_path / ".app_commands_sync_data" / f"{USER_ID}.json"
    path.parent.mkdir()
    path.write_text(json.dumps(OLD_MARKER), encoding="utf-8")
    return path


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_refused_update_keeps_the_old_marker(marker):
    """O bug: o disnake engole a recusa do PUT e a marca era gravada como se os comandos tivessem sido publicados."""
    bot = SyncBot(FakeHTTP(put_error=http_error(400, 50035)))

    await bot.sync_app_commands(force=True)

    assert len(bot.http.puts) == 1
    assert json.loads(marker.read_text(encoding="utf-8")) == OLD_MARKER


def published_by(bot, *extra):
    """O que o Discord devolveria depois de publicar os comandos do bot, com os campos que ele acrescenta."""
    own = []
    for i, command in enumerate(bot.application_commands):
        command.body.localize(bot.i18n)
        body = command.body.to_dict()
        own.append(
            {
                **body,
                "id": str(500 + i),
                "application_id": str(APP_ID),
                "version": "7",
                "name_localizations": None,
                "dm_permission": body["contexts"] is None,  # a API devolve os dois campos
            }
        )
    return [*own, *copy.deepcopy(extra)]


def identities(published):
    return sorted((command["type"], command["name"]) for command in published)


OWN = [(1, "play"), (1, "skip"), (2, "Perfil")]


@pytest.mark.asyncio
async def test_the_entry_point_is_sent_back_and_the_successful_answer_with_it_is_marked(marker):
    """A resposta do PUT traz o tipo 4: o disnake levantaria ``TypeError`` aqui, depois de a gravação ter dado certo."""
    bot = SyncBot(FakeHTTP([ENTRY_POINT]))

    assert await bot.sync_app_commands(force=True) == []

    [(scope, payload)] = bot.http.puts
    assert scope is None
    assert [c for c in payload if c["type"] == 4] == [
        {
            "type": 4,
            "name": "Launch",
            "name_localizations": {"pt-BR": "Abrir"},
            "description": "",
            "handler": 2,
            "integration_types": [0],
            "contexts": [0, 1, 2],
            "default_member_permissions": None,
            "nsfw": False,
        }
    ]  # sem os campos do Discord nem os obsoletos que ``contexts`` substitui
    assert identities(bot.http.published[None]) == [*OWN, (4, "Launch")]
    assert set(json.loads(marker.read_text(encoding="utf-8"))) == {"hash", "synced_at"}
    assert bot.get_global_command_named("play").id  # as menções </play:id> seguem funcionando


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [(), (ENTRY_POINT,)])
async def test_equal_commands_send_nothing(marker, extra):
    """A primeira subida com a marca do formato antigo: só a leitura, nenhum PUT; a marca passa ao formato novo."""
    bot = SyncBot(FakeHTTP())
    bot.http.published[None] = published_by(bot, *extra)

    assert await bot.sync_app_commands(force=True) == []

    assert (bot.http.gets, bot.http.puts) == (1, [])
    assert "hash" in json.loads(marker.read_text(encoding="utf-8"))
    assert bot.get_global_command_named("play").id  # o cache do disnake também é preenchido sem PUT


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["description", "removed"])
async def test_a_different_published_list_is_one_update(marker, change):
    bot = SyncBot(FakeHTTP())
    published = published_by(bot, ENTRY_POINT)
    play = next(command for command in published if command["name"] == "play")
    if change == "description":
        play["description"] = "Texto antigo"  # os mesmos nomes: só o conteúdo difere
    else:
        published.append({**play, "id": "777", "name": "sumiu"})
    bot.http.published[None] = published

    assert await bot.sync_app_commands(force=True) == []

    assert len(bot.http.puts) == 1
    assert identities(bot.http.published[None]) == [*OWN, (4, "Launch")]
    assert "Tocar" in [command.get("description") for command in bot.http.published[None]]


@pytest.mark.asyncio
async def test_a_published_command_without_type_is_a_slash_command(marker):
    """``type`` é opcional na API e o padrão é 1."""
    bot = SyncBot(FakeHTTP())
    bot.http.published[None] = published_by(bot)
    for command in bot.http.published[None]:
        if command["type"] == 1:
            del command["type"]

    assert await bot.sync_app_commands(force=True) == []

    assert bot.http.puts == []


@pytest.mark.asyncio
async def test_the_current_translations_are_sent(marker):
    """O disnake traduz ao registrar o comando; o que vale é o catálogo do momento do envio."""
    bot = SyncBot(FakeHTTP())

    @bot.slash_command(name=disnake.Localized("queue", key="CHAVE"), description="Fila")
    async def queue(inter):
        pass

    bot.i18n = SimpleNamespace(get={"CHAVE": {"pt-BR": "tocar"}}.get)

    assert await bot.sync_app_commands(force=True) == []

    [(_, payload)] = bot.http.puts
    assert [c["name_localizations"] for c in payload if c["name"] == "queue"] == [{"pt-BR": "tocar"}]


@pytest.mark.asyncio
async def test_a_marker_that_cannot_be_written_does_not_stop_the_bot(marker, monkeypatch, caplog):
    monkeypatch.setattr(command_sync, "write_private_atomic", MagicMock(side_effect=OSError("disco cheio")))
    bot = SyncBot(FakeHTTP())

    assert await bot.sync_app_commands(force=True) == []

    assert json.loads(marker.read_text(encoding="utf-8")) == OLD_MARKER
    assert "Falha ao gravar os dados da sincronização" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("http", "puts", "reason"),
    [
        (lambda: FakeHTTP([{**ENTRY_POINT, "type": 5}]), 0, "tipo desconhecido na aplicação (5)"),
        (lambda: FakeHTTP([{**ENTRY_POINT, "type": "@everyone"}]), 0, "tipo desconhecido na aplicação (inválido)"),
        (
            lambda: FakeHTTP([{**ENTRY_POINT, "type": kind} for kind in range(10, 90)]),
            0,
            "(10, 11, 12, 13, 14 e mais 75)",
        ),
        (lambda: FakeHTTP(get_error=http_error(503, 0)), 0, "HTTP 503"),
        (lambda: FakeHTTP(put_error=http_error(400, 50240)), 1, "código 50240"),
        (lambda: FakeHTTP(put_error=http_error(400, "@everyone")), 1, "HTTP 400, código inválido"),
        (lambda: FakeHTTP([ENTRY_POINT], answer=lambda sent: sent[:-1]), 1, "enviados (faltam: tipo 4 Launch)"),
        (lambda: FakeHTTP(answer=lambda sent: [*sent, {**sent[0], "name": "x"}]), 1, "enviados (1 a mais)"),
        (lambda: FakeHTTP(answer=lambda sent: {"message": "?"}), 1, "não é uma lista"),
    ],
    ids=[
        "unknown_type",
        "type_not_a_number",
        "many_unknown_types",
        "read_failed",
        "refused",
        "code_not_a_number",
        "entry_point_missing",
        "one_too_many",
        "bad_answer",
    ],
)
async def test_any_doubt_keeps_the_marker_and_is_reported(marker, caplog, http, puts, reason):
    bot = SyncBot(http())

    [failure] = await bot.sync_app_commands(force=True)

    assert reason in failure
    assert len(bot.http.puts) == puts  # sem repetição
    assert json.loads(marker.read_text(encoding="utf-8")) == OLD_MARKER
    assert [r.levelname for r in caplog.records if reason in r.getMessage()] == ["ERROR"]


def test_the_entry_point_name_is_shown_without_controls_or_backticks():
    """O nome é de quem configura a Activity e vai para o log e para um bloco de código na resposta ao dono."""
    with pytest.raises(command_sync.SyncError) as caught:
        command_sync.check_answer([{"type": 4, "name": "La```un\x1b[31m\u202ech\n@"}], [])

    assert "tipo 4 La'''un[31mch @)" in str(caught.value)


@pytest.mark.asyncio
async def test_two_syncs_at_once_send_one_update(marker):
    bot = SyncBot(FakeHTTP())

    await asyncio.gather(bot.sync_app_commands(force=True), bot.sync_app_commands(force=True))

    assert (bot.http.gets, len(bot.http.puts)) == (2, 1)


@pytest.mark.asyncio
async def test_test_guilds_get_the_commands_and_one_failure_does_not_stop_the_others(marker):
    bot = SyncBot(FakeHTTP([ENTRY_POINT]), test_guilds=[1, 2])
    bot.http.published[1] = [{**ENTRY_POINT, "type": 9}]

    [failure] = await bot.sync_app_commands(force=True)

    assert "servidor 1" in failure
    assert [scope for scope, _ in bot.http.puts] == [2]  # só o tipo 4 nos globais: nada a apagar
    assert identities(bot.http.published[2]) == OWN
    assert json.loads(marker.read_text(encoding="utf-8")) == OLD_MARKER

    bot.http.published[1] = []
    assert await bot.sync_app_commands(force=True) == []
    assert [scope for scope, _ in bot.http.puts] == [2, 1]  # o servidor 2 já está igual: não envia de novo


@pytest.mark.asyncio
@pytest.mark.regression
@pytest.mark.parametrize("cause", ["refused", "bad_answer", "second_guild_fails"])
async def test_the_cleared_marker_is_gone_once_the_bot_publishes_so_a_later_reserve_clears_again(marker, cause):
    """O bug: principal que falhou depois de publicar ficava com a marca de "limpa"; virando reserva, nunca mais era limpo."""
    marker.write_text("[]", encoding="utf-8")
    broken = {"refused": {"put_error": http_error(400, 50035)}, "bad_answer": {"answer": lambda sent: []}}
    bot = SyncBot(FakeHTTP(**broken.get(cause, {})), test_guilds=[1, 2] if cause == "second_guild_fails" else None)
    if cause == "second_guild_fails":
        bot.http.published[2] = [{**ENTRY_POINT, "type": 9}]

    assert len(await bot.sync_app_commands(force=True)) == 1

    assert not marker.exists()
    bot.http.put_error = bot.http.answer = None
    bot.http.published[2] = []
    await bot.clear_remote_commands()
    assert not any(bot.http.published.values())


@pytest.mark.asyncio
async def test_nothing_is_sent_when_the_cleared_marker_cannot_be_deleted(marker, monkeypatch):
    marker.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(type(marker), "unlink", MagicMock(side_effect=PermissionError("só leitura")))
    bot = SyncBot(FakeHTTP())

    [failure] = await bot.sync_app_commands(force=True)

    assert "PermissionError" in failure
    assert bot.http.puts == []


@pytest.mark.asyncio
async def test_closing_the_bot_cancels_a_startup_sync_that_waits_for_discord(marker):
    bot = SyncBot(FakeHTTP())
    waiting = asyncio.Event()

    async def rate_limited(application_id):  # um 429 longo
        waiting.set()
        await asyncio.Event().wait()

    bot.http.get_global_commands = rate_limited
    closed = AsyncMock()

    bot.start_command_sync()
    await waiting.wait()
    task = bot._command_sync_task
    with patch.object(commands.AutoShardedBot, "close", closed):
        await BotCore.close(MagicMock(spec=BotCore, _command_sync_task=task, _clear_commands_task=None))

    assert task.cancelled()
    closed.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_close_called_from_the_sync_task_does_not_cancel_itself():
    """Sem a exceção para a tarefa atual, o ``close`` cancelaria e esperaria a si mesmo, e o bot nunca fecharia."""
    closed = AsyncMock()
    bot = MagicMock(spec=BotCore, _clear_commands_task=None)

    with patch.object(commands.AutoShardedBot, "close", closed):
        bot._command_sync_task = asyncio.create_task(BotCore.close(bot))
        for _ in range(5):  # passos contados do laço: sem a proteção, esperar a tarefa aqui travaria a suíte
            await asyncio.sleep(0)

    closed.assert_awaited_once()
    assert bot._command_sync_task.done() and not bot._command_sync_task.cancelled()


@pytest.mark.asyncio
async def test_an_exception_in_the_startup_sync_is_logged(marker, caplog):
    bot = SyncBot(FakeHTTP())
    bot.sync_app_commands = AsyncMock(side_effect=RuntimeError("falhou"))

    bot.start_command_sync()
    await bot._command_sync_task

    assert "Falha ao sincronizar os comandos do bot TOKEN" in caplog.text


@pytest.mark.asyncio
async def test_dispatch_does_not_depend_on_the_disnake_sync(marker):
    """A sincronização do disnake fica desligada e o comando continua chegando ao código."""
    bot = SyncBot(FakeHTTP())

    @bot.user_command(name="Ping")
    async def ping(inter):
        pass

    data = SimpleNamespace(type=disnake.ApplicationCommandType.user, name="Ping", get=lambda key: None)
    inter = SimpleNamespace(data=data, guild_id=1, target=None)
    bot.application_command_can_run = AsyncMock(return_value=True)
    ping.invoke = AsyncMock()

    await bot.process_application_commands(inter)

    ping.invoke.assert_awaited_once_with(inter)
    assert bot.http.puts == []


# ---------------------------------------------------------------------- reserva: fica sem nenhum comando nosso


def reserve_bot(http, *, main_up=True):
    bot = SyncBot(http, test_guilds=[1, 2])
    bot.identifier = "TOKEN_RESERVE_2"
    bot.pool.wait_main_outcome = AsyncMock(return_value=main_up)
    return bot


@pytest.mark.asyncio
async def test_reserve_ends_with_only_the_entry_point_and_the_second_boot_calls_nothing(marker):
    marker.unlink()
    bot = reserve_bot(FakeHTTP())
    bot.http.published = {None: published_by(bot, ENTRY_POINT), 1: published_by(bot), 2: []}

    await bot.clear_remote_commands()

    assert [scope for scope, _ in bot.http.puts] == [None, 1]  # o servidor 2 já estava vazio
    assert [identities(bot.http.published[scope]) for scope in (None, 1, 2)] == [[(4, "Launch")], [], []]

    await bot.clear_remote_commands()
    assert (bot.http.gets, len(bot.http.puts)) == (3, 2)


@pytest.mark.asyncio
async def test_reserve_with_the_old_empty_marker_calls_nothing(marker):
    marker.write_text("[]", encoding="utf-8")
    bot = reserve_bot(FakeHTTP())

    await bot.clear_remote_commands()

    assert (bot.http.gets, bot.http.puts) == (0, [])
    assert marker.read_text(encoding="utf-8") == "[]"


@pytest.mark.parametrize(
    "raw",
    [b"{quebrado", b"\xff", b'[{"type": 1}, {"type": "x"}]', b"[" * 200_000, b"7", b'{"hash": 7}'],
    ids=["json", "utf8", "mixed_types", "too_deep", "number", "hash_not_text"],
)
def test_a_corrupt_marker_is_unreadable_and_never_an_error(raw):
    assert command_sync.decode_marker(raw) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["main_down", "refused"])
async def test_reserve_keeps_its_commands_when_it_cannot_do_it_safely_and_retries_next_boot(marker, cause):
    marker.write_text("{quebrado", encoding="utf-8")  # marca ilegível = ainda não limpou
    bot = reserve_bot(FakeHTTP(put_error=http_error(400, 50240)), main_up=cause != "main_down")
    bot.http.published[None] = published_by(bot)

    await bot.clear_remote_commands()

    assert marker.read_text(encoding="utf-8") == "{quebrado"
    assert bot.http.gets == (0 if cause == "main_down" else 3)  # sem o principal logado a reserva não mexe em nada


@pytest.mark.asyncio
async def test_the_owner_reload_answers_why_the_commands_were_not_updated(monkeypatch):
    monkeypatch.setattr(legacy_cmds, "load_config", dict)
    bot = MagicMock(extensions={})
    bot.pool.get_all_bots.return_value = [bot]
    bot.load_modules.return_value = {"loaded": ["misc"], "reloaded": [], "failed": []}
    ctx = MagicMock(spec=disnake.MessageInteraction)
    ctx.response.defer = AsyncMock()

    async def sync(force):
        ctx.response.defer.assert_awaited_once()  # o botão do painel expira em 3 s: adiado antes de falar com o Discord
        return [f"comandos do servidor {i}: código 50240" for i in range(50)]

    bot.sync_app_commands = sync

    answer = await legacy_cmds.Owner.reload.callback(SimpleNamespace(bot=bot), ctx)

    assert "não confirmada" in answer and "código 50240" in answer
    assert "e mais 45" in answer and "servidor 5:" not in answer


# ---------------------------------------------------------------------- /player (Activity): só onde o dono listou

HOME = 555_000_000_000_000_001
ACTIVITY_OFF = [
    {"ACTIVITY_ENABLED": False, "ACTIVITY_COMMAND_GUILDS": str(HOME)},
    {"ACTIVITY_ENABLED": False, "ACTIVITY_COMMAND_GUILDS": "all"},
    {"ACTIVITY_ENABLED": True, "ACTIVITY_COMMAND_GUILDS": ""},
    {"ACTIVITY_ENABLED": True, "ACTIVITY_COMMAND_GUILDS": "all,meu servidor"},
]


def with_activity(bot, enabled=True, guilds=str(HOME)):
    bot.config = {"ACTIVITY_ENABLED": enabled, "ACTIVITY_COMMAND_GUILDS": guilds}
    activity.setup(bot)
    return bot


@pytest.mark.asyncio
@pytest.mark.parametrize("config", ACTIVITY_OFF)
async def test_without_the_activity_or_its_servers_the_published_commands_do_not_change(marker, config):
    before = SyncBot(FakeHTTP([ENTRY_POINT]))
    await before.sync_app_commands(force=True)
    published = before.http.published

    bot = with_activity(SyncBot(FakeHTTP()), config["ACTIVITY_ENABLED"], config["ACTIVITY_COMMAND_GUILDS"])
    bot.http.published = copy.deepcopy(published)
    assert await bot.sync_app_commands(force=True) == []

    assert (bot.http.puts, bot.http.gets, bot.http.published) == ([], 1, published)


@pytest.mark.asyncio
async def test_player_goes_only_to_the_listed_server_and_the_globals_and_the_entry_points_stay(marker):
    bot = with_activity(SyncBot(FakeHTTP()))
    bot.http.published = {None: published_by(SyncBot(FakeHTTP()), ENTRY_POINT), HOME: [ENTRY_POINT]}

    assert await bot.sync_app_commands(force=True) == []

    [(scope, payload)] = bot.http.puts
    assert (scope, identities(payload)) == (HOME, [(1, "player"), (4, "Launch")])
    assert "guild_ids" not in payload[0] and payload[0]["contexts"] is None  # campo só de comando global
    assert await bot.sync_app_commands(force=True) == [] and len(bot.http.puts) == 1


@pytest.mark.asyncio
async def test_all_makes_player_a_global_command_for_servers_only(marker):
    bot = with_activity(SyncBot(FakeHTTP([ENTRY_POINT])), guilds=" ALL ")

    await bot.sync_app_commands(force=True)

    [(scope, payload)] = bot.http.puts
    [player] = [command for command in payload if command["name"] == "player"]
    assert (scope, player["contexts"], player["integration_types"]) == (None, [0], [0])
    assert identities(payload) == sorted([*OWN, (1, "player"), (4, "Launch")])


def test_a_reserve_never_has_player_and_a_reload_does_not_repeat_it():
    reserve = SyncBot(FakeHTTP())
    reserve.is_reserve = True
    assert with_activity(reserve).get_slash_command("player") is None

    main = with_activity(SyncBot(FakeHTTP()))
    activity.teardown(main)
    assert main.get_slash_command("player") is None
    assert with_activity(main).get_slash_command("player").guild_ids == (HOME,)


# ---------------------------------------------------------------------- /player sai dos servidores que deixaram a lista

OTHER = 555_000_000_000_000_002
LISTED = f"{HOME},{OTHER}"
STRANGE = {"id": "7", "type": 9, "name": "novidade"}  # de um tipo que não sabemos reenviar


async def published_player(marker, guilds=LISTED):
    """O Discord e a marca depois de o ``/player`` ter saído em ``guilds``."""
    http = FakeHTTP([ENTRY_POINT])
    assert await with_activity(SyncBot(http), guilds=guilds).sync_app_commands(force=True) == []
    http.puts.clear()
    return http, marker.read_bytes()


def player_scopes(http):
    return {scope for scope, commands in http.published.items() for c in commands if c["name"] == "player"}


def recorded(marker):
    return command_sync.decode_player_guilds(marker.read_bytes())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "guilds", "stays"),
    [(True, str(OTHER), {OTHER}), (False, LISTED, set()), (True, "", set()), (True, "all", {None})],
    ids=["left_the_list", "switch_off", "empty_list", "all"],
)
async def test_player_leaves_the_servers_out_of_the_list_and_nothing_else_there_changes(marker, enabled, guilds, stays):
    http, _ = await published_player(marker)
    assert recorded(marker) == (HOME, OTHER)
    rest = [ENTRY_POINT, STRANGE, {"id": "8", "type": 2, "name": "player"}]
    http.published[HOME] += copy.deepcopy(rest)

    assert await with_activity(SyncBot(http), enabled, guilds).sync_app_commands(force=True) == []

    assert player_scopes(http) - {HOME} == stays
    assert http.published[HOME] == rest
    assert [scope for scope, _ in http.puts] == ([None] if guilds == "all" else [])  # o servidor nunca recebe um PUT
    assert recorded(marker) == tuple(guild for guild in stays if guild)

    http.deletes.clear()
    await with_activity(SyncBot(http), enabled, guilds).sync_app_commands(force=True)
    assert http.deletes == []


@pytest.mark.asyncio
async def test_a_failure_in_the_middle_keeps_the_marker_and_player_is_never_twice_in_a_server(marker):
    http, before = await published_player(marker)
    http.delete_errors[OTHER] = http_error(500, 0)

    [failure] = await with_activity(SyncBot(http), guilds="all").sync_app_commands(force=True)

    assert str(OTHER) in failure and marker.read_bytes() == before
    assert player_scopes(http) == {OTHER}  # ainda não é global: apareceria duas vezes lá

    http.delete_errors.clear()
    assert await with_activity(SyncBot(http), guilds="all").sync_app_commands(force=True) == []
    assert (player_scopes(http), recorded(marker)) == ({None}, ())


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["bot_left", "unknown_guild", "already_deleted"])
async def test_a_server_that_is_gone_is_dropped_without_an_error(marker, caplog, cause):
    http, _ = await published_player(marker)
    if cause == "bot_left":
        http.unreachable.add(HOME)
    else:
        http.delete_errors[HOME] = http_error(404, 10004 if cause == "unknown_guild" else 10063)

    assert await with_activity(SyncBot(http), guilds=str(OTHER)).sync_app_commands(force=True) == []

    assert recorded(marker) == (OTHER,)
    assert [record for record in caplog.records if record.levelname == "ERROR"] == []


@pytest.mark.asyncio
async def test_a_listed_server_without_the_bot_does_not_stop_the_record_of_the_others(marker):
    http = FakeHTTP()
    http.unreachable.add(HOME)

    assert await with_activity(SyncBot(http), guilds=LISTED).sync_app_commands(force=True) == []
    assert recorded(marker) == (OTHER,)


@pytest.mark.asyncio
async def test_an_old_marker_still_works_and_the_old_version_reads_the_new_one(marker):
    http, new = await published_player(marker)
    fields = json.loads(new)
    assert isinstance(fields["hash"], str) and command_sync.decode_marker(new) == fields["hash"]

    del fields["player_guilds"]
    marker.write_text(json.dumps(fields), encoding="utf-8")
    assert await with_activity(SyncBot(http), guilds=str(HOME)).sync_app_commands(force=True) == []

    assert (http.deletes, recorded(marker)) == (
        [],
        (HOME,),
    )  # sem a lista não se sabe do outro: nada é apagado às cegas


@pytest.mark.parametrize(
    "raw", [b"{quebrado", b"[]", b"7", b'{"player_guilds": 7}', b'{"player_guilds": ["1", true, -1]}']
)
def test_a_marker_without_a_valid_list_has_no_servers(raw):
    assert command_sync.decode_player_guilds(raw) == ()


@pytest.mark.asyncio
async def test_a_main_that_becomes_a_reserve_also_takes_player_away(marker):
    http, _ = await published_player(marker)

    await reserve_bot(http).clear_remote_commands()

    assert (player_scopes(http), recorded(marker)) == (set(), ())
    assert identities(http.published[None]) == [(4, "Launch")]


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_changed_names_go_to_the_log_escaped_and_capped(marker, caplog):
    bot = SyncBot(FakeHTTP())
    published = published_by(bot, ENTRY_POINT)
    menu = next(command for command in published if command["name"] == "Perfil")  # nome de menu aceita qualquer texto
    names = ["a\nFALSO `x`", *(f"sumiu{n}" for n in range(20))]
    published += [{**menu, "id": str(900 + i), "name": name} for i, name in enumerate(names)]
    bot.http.published[None] = published

    with caplog.at_level("INFO", logger="empiremuse.utils.command_sync"):
        assert await bot.sync_app_commands(force=True) == []

    (line,) = [r.getMessage() for r in caplog.records if "comandos atualizados" in r.getMessage()]
    assert "\n" not in line and "`" not in line
    assert line.endswith("e mais 16") and "sumiu19" not in line
