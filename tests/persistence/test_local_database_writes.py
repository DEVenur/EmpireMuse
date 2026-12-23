"""O banco local: o arquivo é trocado de uma vez, e apagar muitos documentos custa uma gravação."""

import errno
import json
import os
import stat
from datetime import timedelta

import pytest

from empiremuse.utils import track_counts
from empiremuse.utils.atomic_storage import TEMP_SUFFIX, AtomicWriteStorage
from empiremuse.utils.db import LocalDatabase


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "db.json")


@pytest.mark.critical
@pytest.mark.regression
@pytest.mark.parametrize("failing", ["fsync", "replace"])
def test_a_write_cut_in_the_middle_keeps_the_old_file(path, monkeypatch, failing):
    storage = AtomicWriteStorage(path)
    storage.write({"_default": {"1": {"a": 1}}})

    def cut(*_):
        raise OSError("sem energia")

    monkeypatch.setattr(os, failing, cut)
    with pytest.raises(OSError, match="sem energia"):
        storage.write({"_default": {"1": {"a": 2}}})

    assert storage.read() == {"_default": {"1": {"a": 1}}} and not os.path.exists(path + TEMP_SUFFIX)


@pytest.mark.regression
@pytest.mark.parametrize(("code", "raises"), [(errno.EIO, True), (errno.EINVAL, False), (errno.ENOTSUP, False)])
def test_only_an_unsupported_directory_sync_is_ignored(path, monkeypatch, code, raises):
    storage = AtomicWriteStorage(path)
    real = os.fsync

    def fsync(handle):
        if stat.S_ISDIR(os.fstat(handle).st_mode):
            raise OSError(code, "x")
        real(handle)

    monkeypatch.setattr(os, "fsync", fsync)

    if raises:
        with pytest.raises(OSError, match="x"):
            storage.write({"a": 1})
    else:
        storage.write({"a": 1})
    assert storage.read() == {"a": 1}


@pytest.mark.regression
def test_the_file_keeps_its_mode_and_is_read_back_after_the_swap(path):
    storage = AtomicWriteStorage(path)
    os.chmod(path, 0o640)

    storage.write({"long": "x" * 100})
    storage.write({"short": 1})

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o640
    with open(path) as handle:
        assert json.load(handle) == storage.read() == {"short": 1}


@pytest.mark.regression
def test_a_link_planted_at_the_temporary_name_is_not_followed(path, tmp_path):
    storage = AtomicWriteStorage(path)
    victim = tmp_path / "alheio"
    victim.write_text("intacto")
    os.symlink(victim, path + TEMP_SUFFIX)

    storage.write({"a": 1})

    assert victim.read_text() == "intacto" and storage.read() == {"a": 1} and not os.path.islink(path)


@pytest.mark.regression
def test_what_a_crash_left_behind_is_removed_on_open(path):
    with open(path + TEMP_SUFFIX, "w") as handle:
        handle.write("meio documento")

    AtomicWriteStorage(path)

    assert not os.path.exists(path + TEMP_SUFFIX)


@pytest.mark.asyncio
async def test_the_local_database_writes_through_the_atomic_storage(tmp_path):
    database = LocalDatabase(str(tmp_path))
    await database.update_data(1, {"ver": 1}, db_name="users", collection="global")

    assert isinstance(database._connect["global"].tinydb._storage.storage, AtomicWriteStorage)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_prune_writes_once_per_chunk(tmp_path, monkeypatch):
    """Apagar um a um regravava o arquivo inteiro a cada documento, sem deixar o laço andar."""
    database = LocalDatabase(str(tmp_path))
    where = {"db_name": track_counts.COUNTS_DB, "collection": "global"}
    for n in range(5):
        await database.add_one(f"2020-01-01:{n}", {"day": "2020-01-01"}, expire_at=timedelta(), **where)
    await database.add_one("2026-12-23:hoje", {"day": "2026-12-23"}, expire_at=timedelta(), **where)
    writes = []
    real = AtomicWriteStorage.write
    monkeypatch.setattr(AtomicWriteStorage, "write", lambda self, data: (writes.append(1), real(self, data)))
    monkeypatch.setattr(track_counts, "PRUNE_CHUNK", 2)
    counts = track_counts.TrackCounts(None, enabled=True)

    async def ask(method, *args, **kwargs):
        return await getattr(database, method)(*args, **where, **kwargs)

    monkeypatch.setattr(counts, "_ask", ask)
    await counts._prune("2026-12-23")

    assert len(writes) == 3
    assert [doc["_id"] for doc in await database.query_data(**where)] == ["2026-12-23:hoje"]
