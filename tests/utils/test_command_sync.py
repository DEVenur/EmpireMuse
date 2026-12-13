"""Sincronização segura dos comandos (contrato I9): nunca apaga o comando de entrada da Activity (tipo 4) e nunca marca como feita uma
sincronização que falhou. O disnake é o de verdade; só o HTTP é falso, e responde como o Discord (ids, versão e o 50240)."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import disnake
import pytest
from disnake.ext import commands

from empiremuse.cogs import legacy_cmds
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
        self.gets = 0

    def _read(self, scope):
        self.gets += 1
        if self.get_error:
            raise self.get_error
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
        assert (application_id, with_localizations) == (APP_ID, True)
        return self._read(None)

    async def bulk_upsert_global_commands(self, application_id, payload):
        return self._write(None, payload)

    async def get_guild_commands(self, application_id, guild_id, *, with_localizations=True):
        return self._read(guild_id)

    async def bulk_upsert_guild_commands(self, application_id, guild_id, payload):
        return self._write(guild_id, payload)


class SyncBot(commands.InteractionBot):
    """O bot do disnake, sem rede, com os métodos de sincronização do ``BotCore``."""

    sync_app_commands = BotCore.sync_app_commands
    clear_remote_commands = BotCore.clear_remote_commands
    _clear_remote_commands = BotCore._clear_remote_commands
    is_reserve = False
    identifier = "TOKEN"
    user = SimpleNamespace(id=USER_ID)
    application_id = APP_ID

    def __init__(self, http, *, test_guilds=None):
        super().__init__(command_sync_flags=commands.CommandSyncFlags.none(), test_guilds=test_guilds)
        self.http = self._connection.http = http
        self._connection.application_id = APP_ID
        self._clear_commands_task = None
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
        {k: v for k, v in ENTRY_POINT.items() if k not in ("id", "application_id", "version")}
    ]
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
async def test_a_changed_and_a_removed_command_are_one_update(marker):
    bot = SyncBot(FakeHTTP())
    published = published_by(bot, ENTRY_POINT)
    published[0]["description"] = "Texto antigo"
    published.append({**published[1], "id": "777", "name": "sumiu"})
    bot.http.published[None] = published

    assert await bot.sync_app_commands(force=True) == []

    assert len(bot.http.puts) == 1
    assert identities(bot.http.published[None]) == [*OWN, (4, "Launch")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("http", "puts", "reason"),
    [
        (lambda: FakeHTTP([{**ENTRY_POINT, "type": 5}]), 0, "tipo desconhecido na aplicação (5)"),
        (lambda: FakeHTTP(get_error=http_error(503, 0)), 0, "HTTP 503"),
        (lambda: FakeHTTP(put_error=http_error(400, 50240)), 1, "código 50240"),
        (lambda: FakeHTTP([ENTRY_POINT], answer=lambda sent: sent[:-1]), 1, "não traz os mesmos comandos"),
        (lambda: FakeHTTP(answer=lambda sent: {"message": "?"}), 1, "não é uma lista"),
    ],
    ids=["unknown_type", "read_failed", "refused", "entry_point_missing", "bad_answer"],
)
async def test_any_doubt_keeps_the_marker_and_is_reported(marker, caplog, http, puts, reason):
    bot = SyncBot(http())

    [failure] = await bot.sync_app_commands(force=True)

    assert reason in failure
    assert len(bot.http.puts) == puts  # sem repetição
    assert json.loads(marker.read_text(encoding="utf-8")) == OLD_MARKER
    assert [r.levelname for r in caplog.records if reason in r.getMessage()] == ["ERROR"]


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
    bot.sync_app_commands = AsyncMock(return_value=["comandos globais: o Discord respondeu HTTP 400, código 50240"])

    answer = await legacy_cmds.Owner.reload.callback(
        SimpleNamespace(bot=bot), MagicMock(spec=disnake.MessageInteraction)
    )

    assert "código 50240" in answer
