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


def test_erasure_clears_all_three_drawers_only_for_the_person_erased():
    refs = RefStore(clock=lambda: 0)
    for keep, get in [(refs.keep, refs.get), (refs.keep_list, refs.get), (refs.keep_undo, refs.undo)]:
        (mine,) = keep(1, [SimpleNamespace()])
        (other,) = keep(2, [SimpleNamespace()])
        refs.forget_user(1)
        assert get(1, mine) is None
        assert get(2, other) is not None
