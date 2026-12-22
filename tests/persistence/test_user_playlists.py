"""As playlists de cada pessoa no banco: só o dono lê e muda, duas gravações ao mesmo tempo, os limites e o apagamento de dados (PT-31, PT-33)."""

import asyncio

import pytest
import pytest_asyncio

from empiremuse.rules.erasure import ErasureStatus
from empiremuse.rules.user_playlists import (
    FAVORITES,
    NO_FAVORITES,
    Add,
    Item,
    Limits,
    PlaylistFull,
    Remove,
    Rename,
    apply_ops,
    favorites_key,
)
from empiremuse.utils.user_locks import UserLocks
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
MINE = favorites_key(ALVO)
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


def song(n):
    return Item(f"{n:016x}", "youtube", f"Música {n}", "Artista", 1000, f"https://www.youtube.com/watch?v=video{n:06d}")


def star(world, n, on=True, by=None):
    return world.store.star(by or writer(world), song(n), on)


async def starred(world):
    return [item.title for item in (await world.store.favorites(ALVO)).items]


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

    favorites, *others = await world.store.summaries(ALVO)
    assert (favorites, [found.name for found in others]) == (NO_FAVORITES, ["Primeira", "Segunda"])
    changed = await world.store.change(
        writer(world), first.id, 1, lambda playlist: apply_ops(playlist, [Remove(SONG.item_id)], 5)
    )
    changed = changed.playlist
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


async def test_a_copy_that_passes_the_limit_of_songs_is_refused_and_the_original_stays(world):
    mine = await world.store.create(writer(world), "Festa", [song(n) for n in range(3)])
    world.store.limits = Limits(3, 2)  # a configuração baixou

    with pytest.raises(PlaylistFull):
        await world.store.copy(writer(world), mine.id)
    assert await saved(world) == {mine.id}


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
        await world.store.create(writer(world), "Minha", [SONG], description="Privada")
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


async def test_a_playlist_made_after_the_erasure_stays_even_with_the_clock_set_back(world):
    old = await world.store.create(writer(world), "Antiga")
    doc = await world.database.find_doc(old.id, db_name=PLAYLISTS_DB, collection="global")
    world.parede.avancar(1)
    await world.service.erase_user(ALVO, source="slash")

    await gravar(world, "global", PLAYLISTS_DB, old.id, dict(doc))  # outro processo gravou de volta o que tinha lido
    world.parede.avancar(-30)  # o relógio de parede voltou
    world.relogio.avancar(1)
    new = await world.store.create(writer(world), "Depois do apagamento")
    world.gate.set()
    await world.service.wait_rechecks()

    assert await saved(world) == {new.id}


async def test_a_playlist_made_between_two_erasures_written_back_late_leaves_even_with_the_clock_set_back(world):
    await world.store.create(writer(world), "Antiga")
    world.parede.avancar(1)
    await world.service.erase_user(ALVO, source="slash")
    world.parede.avancar(-30)  # o relógio de parede voltou entre os dois apagamentos
    world.relogio.avancar(1)
    between = await world.store.create(writer(world), "Entre os dois")
    doc = await world.database.find_doc(between.id, db_name=PLAYLISTS_DB, collection="global")
    world.parede.avancar(1)
    world.relogio.avancar(1)
    await world.service.erase_user(ALVO, source="slash")

    await gravar(
        world, "global", PLAYLISTS_DB, between.id, dict(doc)
    )  # outro processo gravou de volta o que tinha lido
    world.gate.set()
    await world.service.wait_rechecks()

    assert await saved(world) == set()


async def test_a_playlist_written_back_late_leaves_when_the_clock_went_back_before_the_first_erasure(world):
    old = await world.store.create(writer(world), "Antiga")
    doc = await world.database.find_doc(old.id, db_name=PLAYLISTS_DB, collection="global")
    world.parede.avancar(-30)  # o relógio de parede voltou antes do primeiro apagamento
    await world.service.erase_user(ALVO, source="slash")

    await gravar(world, "global", PLAYLISTS_DB, old.id, dict(doc))  # outro processo gravou de volta o que tinha lido
    world.gate.set()
    await world.service.wait_rechecks()

    assert await saved(world) == set()


# ---------------------------------------------------------------------- favoritas


async def test_reading_the_favourites_writes_nothing_and_the_first_star_creates_them(world):
    await world.store.summaries(ALVO)
    assert (await world.store.get(ALVO, FAVORITES), await world.store.all(ALVO)) == (NO_FAVORITES, [])
    assert await saved(world) == set()

    first = await star(world, 1)

    assert (first.playlist.id, first.playlist.rev, first.playlist.created_at > 0) == (FAVORITES, 1, True)
    assert (await saved(world), await starred(world)) == ({MINE}, ["Música 1"])
    assert await world.store.favorites(OTHER) == NO_FAVORITES


async def test_two_first_stars_at_once_make_one_document_with_both(world):
    await asyncio.gather(star(world, 1), star(world, 2))
    assert (await saved(world), await starred(world)) == ({MINE}, ["Música 1", "Música 2"])


@pytest.mark.parametrize("before", [[], [9]], ids=["first star", "later star"])
async def test_a_star_by_another_process_in_between_is_kept(world, monkeypatch, before):
    for n in before:
        await star(world, n)
    save = world.database.save_doc_cas
    elsewhere = UserPlaylists(world.pool, world.store.limits, wall_clock=world.parede)

    async def late(key, doc, **kwargs):
        monkeypatch.setattr(world.database, "save_doc_cas", save)
        monkeypatch.setattr(world.pool, "user_locks", UserLocks())  # o lock é de cada processo
        await elsewhere.star(writer(world), song(1), True)
        return await save(key, doc, **kwargs)

    monkeypatch.setattr(world.database, "save_doc_cas", late)
    await star(world, 2)

    assert await starred(world) == [f"Música {n}" for n in (*before, 1, 2)]


async def test_the_second_failure_gives_up_without_writing_over(world, monkeypatch):
    await star(world, 1)
    tries = []

    async def lost(key, doc, **kwargs):
        tries.append(kwargs["expected_rev"])
        return False

    with monkeypatch.context() as patched:
        patched.setattr(world.database, "save_doc_cas", lost)
        with pytest.raises(PlaylistsUnavailable):
            await star(world, 2)
    assert (tries, await starred(world)) == ([1, 1], ["Música 1"])


async def test_the_same_state_writes_nothing(world):
    await star(world, 1)
    for on, n in ((True, 1), (False, 2)):
        assert (await star(world, n, on)).playlist.rev == 1
    add = await world.store.change(writer(world), FAVORITES, 1, lambda mine: apply_ops(mine, [Add(song(1))], 5))
    off = await star(world, 1, False)

    assert (add.playlist.rev, off.playlist.rev, off.playlist.items) == (1, 2, ())
    assert [gone.item.title for gone in off.removed] == ["Música 1"]


async def test_the_favourites_do_not_count_in_the_limit_and_do_not_pass_the_one_of_songs(world):
    await star(world, 0)
    for _ in range(3):
        await world.store.create(writer(world), "Minha")
    for n in range(1, 5):
        await star(world, n)

    with pytest.raises(PlaylistFull):
        await star(world, 5)
    assert len(await starred(world)) == 5
    with pytest.raises(TooManyPlaylists):
        await world.store.copy(writer(world), FAVORITES)


async def test_the_copy_of_the_favourites_is_an_ordinary_playlist(world):
    await star(world, 1)

    copy = await world.store.copy(writer(world), FAVORITES)

    assert (copy.name, copy.favorites, copy.items) == ("Minhas favoritas (2)", False, (song(1),))


async def test_the_database_id_of_the_favourites_is_not_an_id(world):
    await star(world, 1)
    for user_id in (ALVO, OTHER):
        with pytest.raises(PlaylistNotFound):
            await world.store.get(user_id, MINE)


async def test_damaged_favourites_stay_as_they_are_and_out_of_the_lists(world, caplog):
    kept = await world.store.create(writer(world), "Festa")
    await star(world, 1)
    doc = await world.database.find_doc(MINE, db_name=PLAYLISTS_DB, collection="global")
    broken = {**doc, "items": [*doc["items"], "lixo"]}
    await gravar(world, "global", PLAYLISTS_DB, MINE, dict(broken))

    for attempt in (star(world, 2), world.store.favorites(ALVO), world.store.copy(writer(world), FAVORITES)):
        with pytest.raises(PlaylistsUnavailable):
            await attempt
    assert await world.store.summaries(ALVO) == await world.store.all(ALVO) == [kept]
    assert (await world.database.find_doc(MINE, db_name=PLAYLISTS_DB, collection="global"))["items"] == broken["items"]
    assert MINE not in caplog.text and str(ALVO) not in caplog.text


async def test_a_star_begun_before_the_erasure_leaves_nothing_and_a_later_one_stays(world):
    await star(world, 1)
    late = writer(world)
    report = await world.service.erase_user(ALVO, source="slash")
    assert report.counts[PLAYLISTS_DB] == 1

    with pytest.raises(PlaylistWriteDropped):
        await star(world, 2, by=late)
    assert await saved(world) == set()

    world.parede.avancar(1)
    world.relogio.avancar(1)
    await star(world, 3)
    world.gate.set()
    await world.service.wait_rechecks()
    assert await starred(world) == ["Música 3"]


async def test_an_erasure_between_the_two_tries_of_a_star_leaves_nothing(world, monkeypatch):
    erasing = []

    async def lost(key, doc, **kwargs):
        erasing.append(asyncio.ensure_future(world.service.erase_user(ALVO, source="slash")))
        await asyncio.sleep(0)  # o apagamento entra na fila do lock antes da segunda tentativa
        return False

    monkeypatch.setattr(world.database, "save_doc_cas", lost)

    with pytest.raises(PlaylistWriteDropped):
        await star(world, 1)
    await asyncio.gather(*erasing)
    assert (len(erasing), await saved(world)) == (1, set())
