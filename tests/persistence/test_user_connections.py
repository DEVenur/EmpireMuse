"""As contas ligadas no banco: o uso por dia, a remoção depois de 180 dias, duas gravações ao mesmo tempo e o apagamento (PT-33)."""

import asyncio

import pytest
import pytest_asyncio

from empiremuse.rules.erasure import ErasureStatus
from empiremuse.rules.user_connections import Connection
from empiremuse.utils.user_connections import (
    CONNECTIONS_DB,
    ConnectionsUnavailable,
    ConnectionWriteDropped,
    UserConnections,
    expire_forever,
)
from tests.support.erasure_world import ALVO, PREFIXO_DO_ALVO, gravar, ids_da_colecao, montar_mundo

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]

OTHER = PREFIXO_DO_ALVO
DAY = 24 * 60 * 60
CHANNEL = Connection("youtube", "UC" + "a" * 22, "Ana", 1_700_000_000_000, "2023-11-14")  # o dia do relógio do mundo
PROFILE = Connection("spotify", "ana.silva", "Ana", 1_700_000_000_000, "2023-11-14")


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path / "runtime"))
    world = montar_mundo(tmp_path)
    world.store = UserConnections(world.pool, wall_clock=world.parede)
    find = world.database.find_doc

    async def as_on_the_network(*args, **kwargs):  # o banco local nunca cede a vez, e o lock não faria falta
        doc = await find(*args, **kwargs)
        await asyncio.sleep(0)
        return doc

    monkeypatch.setattr(world.database, "find_doc", as_on_the_network)
    yield world
    for task in list(world.service._tasks):
        task.cancel()
    await asyncio.gather(*world.service._tasks, return_exceptions=True)


def writer(world, user_id=ALVO, alive=lambda: True):
    return world.store.writer(user_id, alive)


async def saved(world):
    return await ids_da_colecao(world, "global", CONNECTIONS_DB)


async def test_replacing_drops_what_did_not_come_and_an_empty_list_leaves_no_document(world):
    await world.store.replace(writer(world), [CHANNEL, PROFILE])
    await world.store.replace(writer(world, OTHER), [CHANNEL])

    await world.store.replace(writer(world), [PROFILE])
    assert await world.store.all(ALVO) == (PROFILE,)

    await world.store.replace(writer(world), [])
    assert await saved(world) == {str(OTHER)}


async def test_disconnecting_one_account_during_a_use_of_the_other_loses_neither_change(world):
    await world.store.replace(writer(world), [CHANNEL, PROFILE])
    world.parede.avancar(3 * DAY)

    used, _ = await asyncio.gather(
        world.store.use(writer(world), "youtube"), world.store.disconnect(writer(world), "spotify")
    )

    assert used.last_used_day == "2023-11-17"
    assert await world.store.all(ALVO) == (used,)
    assert await world.store.use(writer(world), "spotify") is None


async def test_the_sweep_removes_only_the_account_unused_for_180_days(world):
    await world.store.replace(writer(world), [CHANNEL, PROFILE])
    await world.store.replace(writer(world, OTHER), [PROFILE])
    await gravar(world, "global", CONNECTIONS_DB, "estragado", {"connections": [], "rev": 1})  # não segura os outros
    world.parede.avancar(179 * DAY)
    used = await world.store.use(writer(world), "youtube")
    assert await world.store.expire() == 0

    world.parede.avancar(DAY)
    assert await world.store.all(OTHER) == ()  # não aparece nem antes da limpeza
    slept = []

    async def once(seconds):
        slept.append(seconds)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await expire_forever(world.store, sleep=once)

    assert slept == [DAY]
    assert await saved(world) == {str(ALVO), "estragado"}
    doc = await world.database.find_doc(ALVO, db_name=CONNECTIONS_DB, collection="global")
    assert [entry["type"] for entry in doc["connections"]] == ["youtube"]
    assert await world.store.all(ALVO) == (used,)


async def test_erasing_removes_the_accounts_and_drops_a_link_that_began_before(world):
    await world.store.replace(writer(world), [CHANNEL])
    await world.store.replace(writer(world, OTHER), [CHANNEL])
    late = writer(world)
    world.relogio.avancar(1)

    report = await world.service.erase_user(ALVO, source="slash")

    with pytest.raises(ConnectionWriteDropped):
        await world.store.replace(late, [CHANNEL, PROFILE])
    assert (report.status, report.counts["user_connections"]) == (ErasureStatus.OK, 1)
    assert await saved(world) == {str(OTHER)}


async def test_a_session_that_ended_writes_nothing_and_a_broken_database_is_one_error(world, monkeypatch):
    with pytest.raises(ConnectionWriteDropped):
        await world.store.replace(writer(world, alive=lambda: False), [CHANNEL])

    async def never(*_args, **_kwargs):
        return False

    monkeypatch.setattr(world.database, "save_doc_cas", never)  # outro processo sempre ganha
    with pytest.raises(ConnectionsUnavailable):
        await world.store.replace(writer(world), [CHANNEL])
    assert await saved(world) == set()


@pytest.mark.regression
async def test_a_damaged_rev_does_not_keep_an_expired_account(world):
    await world.store.replace(writer(world), [CHANNEL, PROFILE])
    await world.store.replace(writer(world, OTHER), [PROFILE])
    world.parede.avancar(100 * DAY)
    await world.store.use(writer(world), "youtube")
    for user_id in (ALVO, OTHER):
        doc = await world.database.find_doc(user_id, db_name=CONNECTIONS_DB, collection="global")
        await gravar(world, "global", CONNECTIONS_DB, user_id, {"connections": doc["connections"], "rev": "x"})
    world.parede.avancar(80 * DAY)

    assert await world.store.expire() == 2

    assert await saved(world) == {str(ALVO)}
    assert [connection.type for connection in await world.store.all(ALVO)] == ["youtube"]
    assert await world.store.expire() == 0


@pytest.mark.regression
async def test_an_erasure_during_the_rebuild_of_a_damaged_document_is_not_undone(world, monkeypatch):
    await world.store.replace(writer(world), [CHANNEL, PROFILE])
    doc = await world.database.find_doc(ALVO, db_name=CONNECTIONS_DB, collection="global")
    await gravar(world, "global", CONNECTIONS_DB, ALVO, {"connections": doc["connections"], "rev": "x"})
    delete = world.database.delete_many

    async def after_the_other_process(*args, **kwargs):
        await delete(*args, **kwargs)  # o apagamento de outro processo, entre a leitura e este delete
        return await delete(*args, **kwargs)

    monkeypatch.setattr(world.database, "delete_many", after_the_other_process)

    await world.store.disconnect(writer(world), "youtube")

    assert await saved(world) == set()


async def test_one_database_error_does_not_end_the_daily_sweep(world, monkeypatch):
    await world.store.replace(writer(world), [CHANNEL])
    world.parede.avancar(180 * DAY)
    read, rounds = world.database.iter_data, []

    async def day(seconds):
        monkeypatch.setattr(world.database, "iter_data", read)
        rounds.append(await saved(world))
        if len(rounds) == 2:
            raise asyncio.CancelledError

    def broken(**_kwargs):
        raise OSError("banco fora")

    monkeypatch.setattr(world.database, "iter_data", broken)
    with pytest.raises(asyncio.CancelledError):
        await expire_forever(world.store, sleep=day)

    assert rounds == [{str(ALVO)}, set()]


async def test_a_write_that_loses_to_another_process_once_is_tried_again(world, monkeypatch):
    write, answers = world.database.save_doc_cas, [False]

    async def loses_once(*args, **kwargs):
        return answers.pop() if answers else await write(*args, **kwargs)

    monkeypatch.setattr(world.database, "save_doc_cas", loses_once)
    await world.store.replace(writer(world), [CHANNEL])

    assert await world.store.all(ALVO) == (CHANNEL,)
