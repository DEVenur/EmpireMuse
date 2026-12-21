"""O vencimento das músicas guardadas para a tela (``player/refs.py``), no relógio simulado."""

import asyncio
from types import SimpleNamespace

import pytest

from empiremuse.player.refs import REF_TTL_S, RefStore
from tests.support.simulated_loop import simulated_run

pytestmark = [pytest.mark.critical, pytest.mark.regression]


def test_what_expired_leaves_the_memory_without_another_request():
    async def scene():
        loop = asyncio.get_running_loop()
        refs = RefStore(loop.time, loop.call_later)
        refs.keep_undo(1, [SimpleNamespace()])
        await asyncio.sleep(60)
        refs.keep(2, [SimpleNamespace()])
        await asyncio.sleep(REF_TTL_S - 59)
        first = (dict(refs._undo), list(refs._users))
        await asyncio.sleep(60)
        second = dict(refs._users)
        refs.keep_list(
            3, [SimpleNamespace()]
        )  # só uma lista de descobrir: a limpeza volta a ser marcada depois de tudo sair
        await asyncio.sleep(REF_TTL_S + 1)
        return first, second, dict(refs._lists)

    assert simulated_run(scene()) == (({}, [2]), {}, {})
