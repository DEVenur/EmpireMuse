"""``/player``: a resposta do tipo 12, o link do painel quando ela falha e o token da interação fora do log (PT-18).

O disnake é o de verdade, inclusive quem monta o endereço da resposta; só a sessão HTTP é falsa. Nada chama o Discord."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import disnake
import pytest
from disnake.interactions.base import InteractionResponse

from empiremuse.cogs import activity
from empiremuse.logs.setup import LIBRARY_LOGGERS

pytestmark = pytest.mark.critical

TOKEN = "token-falso-da-interacao"
CALLBACK = f"https://discord.com/api/v10/interactions/77/{TOKEN}/callback"
PANEL = "https://painel.exemplo.com"


class Answer:
    def __init__(self, status, code=0):
        self.status, self.reason = status, "motivo"
        self.headers = {"Content-Type": "application/json"}
        self.body = json.dumps({"code": code, "message": f"recusado em {CALLBACK}"}) if status >= 300 else ""

    async def text(self, encoding):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class Hang(Answer):
    async def __aenter__(self):
        await asyncio.Event().wait()


class FakeSession:
    """Responde na ordem dada; uma exceção na lista é levantada, como numa queda de rede."""

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    def request(self, method, url, *, data, headers, params):
        self.sent.append((method, url, json.loads(data)))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def interaction(session, panel=PANEL):
    i18n = SimpleNamespace(for_guild_within=AsyncMock(return_value=lambda key, **values: f"{key} {values}"))
    inter = SimpleNamespace(
        id=77,
        token=TOKEN,
        guild_id=1,
        guild=object(),
        _session=session,
        bot=SimpleNamespace(pool=SimpleNamespace(i18n=i18n, public_panel_url=panel)),
        _state=SimpleNamespace(allowed_mentions=None),
    )
    inter.response = InteractionResponse(inter)
    return inter


@pytest.fixture
def logs(caplog):
    """Tudo em DEBUG, com as bibliotecas no nível que o ``configure_logging`` lhes dá."""
    caplog.set_level(logging.DEBUG)
    for name in LIBRARY_LOGGERS:
        caplog.set_level(logging.WARNING, logger=name)
    return caplog


@pytest.mark.asyncio
async def test_player_answers_type_12_once_and_the_token_is_in_no_log(logs):
    session = FakeSession(Answer(204))
    inter = interaction(session)

    await activity.player(inter)

    assert session.sent == [("POST", CALLBACK, {"type": 12})]
    assert inter.response.is_done()  # um erro depois disto vira mensagem seguinte, nunca outra primeira resposta
    assert logs.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "reason"),
    [
        (Answer(400, 50035), "HTTP 400, código 50035"),
        (Answer(403, 50001), "HTTP 403, código 50001"),
        (aiohttp.ClientError(f"caiu em {CALLBACK}"), "ClientError"),
        (Hang(204), "TimeoutError"),
    ],
)
async def test_a_refusal_sends_the_panel_link_only_to_the_person(logs, monkeypatch, first, reason):
    monkeypatch.setattr(activity, "LAUNCH_SECONDS", 0.01)
    session = FakeSession(first, Answer(204))

    await activity.player(interaction(session))

    _, (_, url, body) = session.sent
    assert (url, body["type"], body["data"]["flags"]) == (CALLBACK, 4, disnake.MessageFlags(ephemeral=True).value)
    assert "activity.failed " in body["data"]["content"] and PANEL in body["data"]["content"]
    assert [record.getMessage() for record in logs.records] == [f"A Activity não abriu no servidor [1]: {reason}"]
    assert TOKEN not in logs.text


@pytest.mark.asyncio
async def test_without_a_panel_the_message_has_no_link():
    session = FakeSession(Answer(400, 50035), Answer(204))

    await activity.player(interaction(session, panel=""))

    assert session.sent[1][2]["data"]["content"].startswith("activity.failed_no_panel")


@pytest.mark.asyncio
async def test_an_expired_interaction_ends_quietly_without_the_token_in_the_log(logs):
    """As duas respostas falham: nada sobe para o tratador de erros, que registraria o traceback e tentaria responder de novo."""
    await activity.player(interaction(FakeSession(Answer(404, 10062), Answer(404, 10062))))

    assert len(logs.records) == 2 and all(record.exc_info is None for record in logs.records)
    assert TOKEN not in logs.text


@pytest.mark.asyncio
async def test_a_stuck_answer_does_not_hold_the_command(monkeypatch):
    monkeypatch.setattr(activity, "LAUNCH_SECONDS", 0.01)
    monkeypatch.setattr(activity, "REPLY_SECONDS", 0.01)

    await asyncio.wait_for(activity.player(interaction(FakeSession(Hang(204), Hang(204)))), 2)


def test_the_answers_fit_in_the_three_seconds_of_discord():
    from empiremuse.i18n.service import FIRST_RESPONSE_BUDGET

    assert activity.LAUNCH_SECONDS + FIRST_RESPONSE_BUDGET + activity.REPLY_SECONDS < 3


def test_the_command_does_not_ask_for_a_free_music_bot():
    added = []
    config = {"ACTIVITY_ENABLED": True, "ACTIVITY_COMMAND_GUILDS": "555000000000000001,errado"}
    activity.setup(SimpleNamespace(is_reserve=False, config=config, add_slash_command=added.append))

    assert [command.extras for command in added] == [{"skip_music_bot": True}]
