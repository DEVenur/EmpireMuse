"""As playlists de cada pessoa no banco: só o dono lê e muda, duas gravações ao mesmo tempo, os limites e o apagamento de dados (PT-31, PT-33)."""

import asyncio

import pytest
import pytest_asyncio

from empiremuse.rules.erasure import ErasureStatus
from empiremuse.rules.user_playlists import Item, Limits, Remove, Rename, apply_ops
from empiremuse.utils.user_playlists import (
    PLAYLISTS_DB,
    PlaylistConflict,
    PlaylistNotFound,
    PlaylistsUnavailable,
    PlaylistWriteDropped,
    TooManyPlaylists,
    UserPlaylists,
)
from tests.support.erasure_world import ALVO, PREFIXO_DO_ALVO, gravar, ids_da_colecao, montar_mundo

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]

OTHER = PREFIXO_DO_ALVO
SONG = Item("a" * 16, "youtube", "Música", "Artista", 1000, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path / "runtime"))
    world = montar_mundo(tmp_path)
    world.store = UserPlaylists(world.pool, Limits(3, 5), wall_clock=world.parede)
    query = world.database.query_data

    async def as_on_the_network(*args, **kwargs):  # o banco local nunca cede a vez, e o lock não faria falta
        docs = await query(*args, **kwargs)
        await asyncio.sleep(0)
        return docs

    monkeypatch.setattr(world.database, "query_data", as_on_the_network)
    yield world
    for task in list(world.service._tasks):
        task.cancel()
    await asyncio.gather(*world.service._tasks, return_exceptions=True)


def writer(world, user_id=ALVO, alive=lambda: True):
    return world.store.writer(user_id, alive)


def rename(name):
    return lambda playlist: apply_ops(playlist, [Rename(name)], 5)


async def saved(world):
    return await ids_da_colecao(world, "global", PLAYLISTS_DB)


async def test_only_the_owner_reads_changes_copies_and_deletes(world):
    mine = await world.store.create(writer(world), "Festa", [SONG])

    for attempt in (
        world.store.get(OTHER, mine.id),
        world.store.change(writer(world, OTHER), mine.id, 1, rename("Tomada")),
        world.store.change(writer(world, OTHER), mine.id, 99, rename("Tomada")),  # nem a versão de agora sai
        world.store.copy(writer(world, OTHER), mine.id),
        world.store.delete(writer(world, OTHER), mine.id, 1),
    ):
        with pytest.raises(PlaylistNotFound):
            await attempt
    assert await world.store.all(OTHER) == []
    assert await world.store.all(ALVO) == [mine]


async def test_the_list_brings_what_the_screen_shows_in_order(world):
    first = await world.store.create(writer(world), "Primeira", [SONG])
    world.parede.avancar(1)
    second = await world.store.create(writer(world), "Segunda")

    assert [found.name for found in await world.store.summaries(ALVO)] == ["Primeira", "Segunda"]
    changed = await world.store.change(
        writer(world), first.id, 1, lambda playlist: apply_ops(playlist, [Remove(SONG.item_id)], 5)
    )
    assert (changed.items, changed.rev, changed.created_at) == ((), 2, first.created_at)
    assert changed.updated_at == second.created_at


async def test_two_writers_with_the_same_version_only_one_gets_in(world):
    mine = await world.store.create(writer(world), "Festa")

    results = await asyncio.gather(
        *(world.store.change(writer(world), mine.id, 1, rename(name)) for name in ("Uma", "Outra")),
        return_exceptions=True,
    )

    assert [getattr(result, "current", None) for result in results] == [None, 2]
    assert (await world.store.get(ALVO, mine.id)).name == "Uma"
    with pytest.raises(PlaylistConflict):
        await world.store.delete(writer(world), mine.id, 1)


async def test_a_change_by_another_process_between_the_read_and_the_write_is_a_conflict(world, monkeypatch):
    mine = await world.store.create(writer(world), "Festa")
    save = world.database.save_doc_cas

    async def late(playlist_id, doc, **kwargs):
        monkeypatch.setattr(world.database, "save_doc_cas", save)
        await save(playlist_id, {**doc, "name": "De outro processo"}, **kwargs)
        return await save(playlist_id, doc, **kwargs)

    monkeypatch.setattr(world.database, "save_doc_cas", late)

    with pytest.raises(PlaylistConflict) as conflict:
        await world.store.change(writer(world), mine.id, 1, rename("Minha"))
    assert conflict.value.current == 2
    assert (await world.store.get(ALVO, mine.id)).name == "De outro processo"


async def test_a_change_by_another_process_between_the_read_and_the_delete_is_a_conflict(world, monkeypatch):
    mine = await world.store.create(writer(world), "Festa")
    delete = world.database.delete_doc_cas

    async def late(playlist_id, **kwargs):
        doc = await world.database.find_doc(playlist_id, db_name=PLAYLISTS_DB, collection="global")
        changed = {**doc, "name": "De outro processo", "rev": 2}
        await world.database.save_doc_cas(
            playlist_id, changed, expected_rev=1, db_name=PLAYLISTS_DB, collection="global"
        )
        return await delete(playlist_id, **kwargs)

    monkeypatch.setattr(world.database, "delete_doc_cas", late)

    with pytest.raises(PlaylistConflict) as conflict:
        await world.store.delete(writer(world), mine.id, 1)
    assert conflict.value.current == 2
    assert await saved(world) == {mine.id}


@pytest.mark.parametrize("copying", [False, True], ids=["create", "copy"])
async def test_requests_at_once_do_not_pass_the_limit(world, copying):
    mine = await world.store.create(writer(world), "Festa", [SONG])

    def ask():
        return world.store.copy(writer(world), mine.id) if copying else world.store.create(writer(world), "Outra")

    results = await asyncio.gather(*(ask() for _ in range(4)), return_exceptions=True)

    assert [type(result) for result in results].count(TooManyPlaylists) == 2
    assert len(await saved(world)) == 3
    assert (await world.store.create(writer(world, OTHER), "De outra pessoa")).name == "De outra pessoa"


async def test_the_copy_has_the_songs_and_its_own_name_and_version(world):
    mine = await world.store.create(writer(world), "Festa", [SONG])
    await world.store.change(writer(world), mine.id, 1, rename("Festa boa"))

    copy = await world.store.copy(writer(world), mine.id)

    assert (copy.name, copy.items, copy.rev, copy.id != mine.id) == ("Festa boa (2)", (SONG,), 1, True)


async def test_a_database_failure_says_only_the_type(world, monkeypatch, caplog):
    async def fails(*args, **kwargs):
        raise RuntimeError("mongodb://segredo")

    monkeypatch.setattr(world.database, "query_data", fails)

    with pytest.raises(PlaylistsUnavailable):
        await world.store.all(ALVO)
    assert "RuntimeError" in caplog.text and "segredo" not in caplog.text


async def test_an_unreadable_document_leaves_a_count_in_the_log_and_nothing_of_it(world, caplog):
    mine = await world.store.create(writer(world), "Festa")
    await gravar(world, "global", PLAYLISTS_DB, "quebrada", {"owner": str(ALVO), "rev": 0, "name": "Particular"})

    assert await world.store.all(ALVO) == [mine]
    assert "1 documento" in caplog.text
    assert not any(text in caplog.text for text in ("quebrada", "Particular", str(ALVO)))


async def test_the_erasure_takes_all_of_the_person_and_nothing_of_the_others(world):
    for _ in range(3):
        await world.store.create(writer(world), "Minha", [SONG])
    theirs = await world.store.create(writer(world, OTHER), "De outra pessoa")
    await gravar(world, "global", PLAYLISTS_DB, "quebrada", {"owner": str(ALVO), "rev": {"$gt": 0}})

    report = await world.service.erase_user(ALVO, source="slash")

    assert (report.status, report.counts[PLAYLISTS_DB]) == (ErasureStatus.OK, 4)
    assert await saved(world) == {theirs.id}


async def test_a_write_begun_before_the_erasure_leaves_nothing(world):
    mine, late = await world.store.create(writer(world), "Festa"), writer(world)
    await world.service.erase_user(ALVO, source="slash")

    for attempt in (
        world.store.create(late, "Importada", [SONG]),
        world.store.copy(late, mine.id),
        world.store.change(late, mine.id, 1, rename("Volta")),
    ):
        with pytest.raises(PlaylistWriteDropped):
            await attempt
    assert await saved(world) == set()


async def test_a_session_that_ends_while_waiting_for_the_lock_writes_nothing(world):
    alive = [True]
    async with world.pool.user_locks.lock(ALVO):
        waiting = asyncio.ensure_future(world.store.create(writer(world, alive=lambda: alive[0]), "Sem sessão"))
        await asyncio.sleep(0)
        alive[0] = False

    with pytest.raises(PlaylistWriteDropped):
        await waiting
    assert await saved(world) == set()


async def test_the_second_pass_takes_what_came_back_and_keeps_what_is_new(world):
    old = await world.store.create(writer(world), "Antiga")
    doc = await world.database.find_doc(old.id, db_name=PLAYLISTS_DB, collection="global")
    world.parede.avancar(1)
    await world.service.erase_user(ALVO, source="slash")

    await gravar(world, "global", PLAYLISTS_DB, old.id, dict(doc))  # outro processo gravou de volta o que tinha lido
    world.parede.avancar(1)
    world.relogio.avancar(1)
    new = await world.store.create(writer(world), "Depois do apagamento")
    world.gate.set()
    await world.service.wait_rechecks()

    assert await saved(world) == {new.id}
