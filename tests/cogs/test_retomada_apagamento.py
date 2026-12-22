"""S-56: os ids apagados desde a subida valem para a retomada sem prazo, até a retomada de TODOS os bots acabar; depois o conjunto se esvazia,
também quando uma retomada falha ou não há nada para retomar."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from empiremuse.cogs.player_resume import PlayerSession
from empiremuse.utils.erasure import ErasureTombstones

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

TTL_S = 600


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    real_sleep = asyncio.sleep

    async def quick(delay, *args, **kwargs):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", quick)  # a retomada espera 1 s entre sessões


def resume_cog(pool, sessions, outcome):
    bot = NS(
        pool=pool,
        player_resuming=False,
        player_resumed=False,
        bot_ready=True,
        wait_until_ready=AsyncMock(),
        config={"PLAYER_SESSIONS_MONGODB": False, "MONGO": False, "EXTRA_HINTS": ""},
        players_resumed={},
        loop=asyncio.get_running_loop(),
    )
    return NS(
        bot=bot,
        get_player_sessions_mongo=AsyncMock(return_value=[]),
        get_player_sessions_local=AsyncMock(return_value=[dict(s) for s in sessions]),
        _radio_owns_session=AsyncMock(return_value=(False, False)),
        resume_player=AsyncMock(side_effect=outcome),
    )


async def resume(cog):
    await PlayerSession.resume_players(cog)
    await asyncio.gather(*cog.bot.players_resumed.values(), return_exceptions=True)
    await asyncio.sleep(0)  # os ``add_done_callback`` das tarefas já acabadas rodam na volta seguinte do laço


@pytest.mark.regression
@pytest.mark.parametrize(
    ("sessions", "outcome"),
    [([], None), ([{"_id": 500}], None), ([{"_id": 500}], RuntimeError("falhou"))],
    ids=["nothing-to-resume", "resumed", "resume-failed"],
)
async def test_the_ids_erased_since_boot_hold_until_every_bot_resumed_then_are_released(sessions, outcome):
    clock = NS(now=0.0)
    tombstones = ErasureTombstones(ttl_s=TTL_S, clock=lambda: clock.now)
    pool = NS(erasure_tombstones=tombstones)
    first, second = resume_cog(pool, sessions, outcome), resume_cog(pool, sessions, outcome)
    pool.get_all_bots = lambda: [first.bot, second.bot]
    tombstones.mark(2)  # na subida, antes de qualquer leitura

    await resume(first)
    clock.now += TTL_S + 1
    tombstones.mark(9)  # outra pessoa: poda a sepultura velha de 2
    assert tombstones.erased_for_resume(2)  # o segundo bot ainda não retomou

    await resume(second)
    assert tombstones.boot_erased == frozenset() and not tombstones.erased_for_resume(2)
    tombstones.mark(4)  # depois das retomadas o conjunto não volta a crescer
    assert tombstones.boot_erased == frozenset()
