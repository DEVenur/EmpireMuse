"""As gravações da sessão de um player saem uma por vez, e a sessão de um player que acabou não volta: em arquivo e no MongoDB.

A gravação "na thread" (ou no banco) fica em ``Store.pending`` até o teste a terminar, inclusive quando quem a esperava foi cancelado."""

import asyncio

import pytest

from empiremuse import paths
from empiremuse.cogs import player_resume
from empiremuse.utils.music import session_store
from tests.support.formatos_reais import BOT_ID, MongoEmMemoria, cog_de_sessoes, jogador_falso

pytestmark = [pytest.mark.asyncio, pytest.mark.critical, pytest.mark.regression]


async def settle():
    for _ in range(30):
        await asyncio.sleep(0)


class Store:
    def __init__(self, kind, monkeypatch, tmp_path):
        self.pending, self.writes, loop = [], 0, asyncio.get_running_loop()
        monkeypatch.setattr(paths, "RUNTIME_DIR", tmp_path)
        self.mongo = MongoEmMemoria() if kind == "mongo" else None
        self.cog = cog_de_sessoes(mongo=self.mongo)

        def run_in_executor(_, function, *args):
            if function is session_store.encode_for_disk:
                return self.hold(lambda: function(*args))
            done = loop.create_future()
            done.set_result(function(*args))
            return done

        monkeypatch.setattr(loop, "run_in_executor", run_in_executor)
        if self.mongo is not None:
            write = self.mongo.update_data

            async def update_data(**kwargs):
                await (await self.hold(lambda: asyncio.ensure_future(write(**kwargs))))

            self.mongo.update_data = update_data

    def hold(self, write):
        self.writes += 1
        future = asyncio.get_running_loop().create_future()
        self.pending.append((write, future))
        return future

    async def finish(self):
        """Termina as gravações em curso, a mais nova primeiro."""
        while self.pending:
            write, future = self.pending.pop()
            result = write()
            if not future.cancelled():
                future.set_result(result)
            await settle()

    async def named(self):
        """Os DJs nomeados da sessão guardada, ou ``None`` sem sessão."""
        if self.mongo is None:
            sessions = session_store.read_local_sessions(BOT_ID)
        else:
            sessions = await session_store.read_mongo_sessions(self.mongo, str(BOT_ID))
        return set(sessions[0]["named_dj"]) if sessions else None


@pytest.fixture(params=["file", "mongo"])
def kind(request):
    return request.param


async def test_an_older_save_never_ends_after_a_newer_one(kind, monkeypatch, tmp_path):
    store, player = Store(kind, monkeypatch, tmp_path), jogador_falso(named_dj={3})
    saves = [asyncio.create_task(store.cog.on_player_dj_list(player))]
    await settle()
    player.named_dj = set()
    saves.append(asyncio.create_task(store.cog.on_player_dj_list(player)))
    await settle()

    await store.finish()
    await asyncio.gather(*saves)

    assert store.writes == 2 and await store.named() == set()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_session_that_ended_is_not_written_back(kind, cancelled, monkeypatch, tmp_path):
    """O fim do player espera a gravação em curso, mesmo a de uma tarefa já cancelada; a que estava na vez não grava nada."""
    store, player = Store(kind, monkeypatch, tmp_path), jogador_falso()
    saves = [asyncio.create_task(store.cog.save_info(player)) for _ in range(2)]
    await settle()
    player.is_closing = True
    if cancelled:
        saves[0].cancel()
    end = asyncio.create_task(store.cog.on_player_destroy(player))
    await settle()

    await store.finish()
    await asyncio.gather(*saves, end, return_exceptions=True)

    assert store.writes == 1 and await store.named() is None


async def test_a_write_that_hangs_does_not_hold_the_end_of_the_player(kind, monkeypatch, tmp_path):
    store, player = Store(kind, monkeypatch, tmp_path), jogador_falso()
    first = asyncio.create_task(store.cog.save_info(player))
    await settle()
    await store.finish()
    await first
    assert await store.named() == set()
    monkeypatch.setattr(player_resume, "SESSION_WAIT_S", 0, raising=False)
    late = asyncio.create_task(store.cog.save_info(player))
    await settle()

    player.is_closing = True
    end = asyncio.create_task(store.cog.on_player_destroy(player))
    await settle()
    assert end.done() and await store.named() is None

    await store.finish()  # a gravação presa enfim termina
    await late
    assert await store.named() is None
