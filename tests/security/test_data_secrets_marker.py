"""ADR-0009: a marca de migração persistida (texto puro só vale num banco legado, de uma subida para outra) e a recuperação do operador
(``EMPIREMUSE_DATA_KEY_ALLOW_UNREADABLE``)."""

from __future__ import annotations

import json
import logging

import pytest

from empiremuse import config_loader
from empiremuse.utils.data_cipher import (
    ALLOW_UNREADABLE_ENV,
    KEY_ENV,
    LEGACY_PLAINTEXT_ENV,
    DataCipher,
    associated_data,
    is_encrypted,
)
from empiremuse.utils.data_migration import run_migration
from empiremuse.utils.data_secrets import DONE, MIGRATING, boot_check, plan_store, plans_trust, read_marker, seal_marker
from empiremuse.utils.secret_fields import SecretCodec
from empiremuse.utils.secret_store import LocalSecretStore
from tests.security.test_data_cipher import (
    KEY_A,
    KEY_A_B64,
    KEY_B,
    RPC_TOKEN,
    SESSION_KEY,
    FakeStore,
    _assert_no_secret_in,
    _Boot,
    _local,
    _no_sleep,
    _pool,
    _raw,
    _seal_user,
    _user,
)

pytestmark = pytest.mark.critical

PLANTED = "plantado-com-o-bot-parado"


async def _boot(database, cipher: DataCipher) -> SecretCodec:
    """O que ``BotPool._setup_data_secrets`` faz num processo novo: codec novo, plano pela marca, migração."""
    codec = SecretCodec(cipher)
    database.install_secret_codec(codec)
    plans = [await plan_store(LocalSecretStore(database), cipher, primary=True)]
    codec.trust_plaintext = plans_trust(plans)
    await run_migration(plans, codec, sleep=_no_sleep)
    return codec


# --- marca de migração ---------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_fresh_legacy_db_still_migrates_and_leaves_a_done_marker(tmp_path):
    database = _local(tmp_path, DataCipher(KEY_A), legacy=False)
    database._connect["global"]["users"].insert_one({"_id": "1", **_user()})

    codec = await _boot(database, DataCipher(KEY_A))

    assert is_encrypted(_raw(database, "1")["token"]) and is_encrypted(_raw(database, "1")["lastfm"]["sessionkey"])
    assert read_marker(DataCipher(KEY_A), await LocalSecretStore(database).marker_doc()) == (DONE, True)
    assert codec.trust_plaintext is False
    assert (await database.find_doc("1", db_name="users", collection="global"))["token"] == RPC_TOKEN


@pytest.mark.asyncio
@pytest.mark.regression
async def test_plaintext_planted_while_down_is_not_trusted_after_a_restart(tmp_path, caplog):
    """Regressão: ``trust_plaintext`` voltava ``True`` a cada subida e a migração seguinte cifrava o texto puro plantado."""
    database = _local(tmp_path, DataCipher(KEY_A), legacy=False)
    database._connect["global"]["users"].insert_one({"_id": "1", **_user()})
    await _boot(database, DataCipher(KEY_A))
    database._connect["global"]["users"].update_one({"_id": "1"}, {"$set": {"token": PLANTED}})
    database.cache.clear()

    with caplog.at_level(logging.DEBUG):
        codec = await _boot(database, DataCipher(KEY_A))  # reinício
        doc = await database.find_doc("1", db_name="users", collection="global")

    assert codec.trust_plaintext is False and doc["token"] == ""
    assert _raw(database, "1")["token"] == PLANTED  # a migração não o cifrou (nunca vira um token que o bot usa)
    assert "1 em texto puro recusado(s)" in caplog.text
    _assert_no_secret_in(caplog.text, PLANTED, RPC_TOKEN, SESSION_KEY)


def _forged_markers() -> list[dict]:
    marker_aad = associated_data("global.global", "data_secrets_migrated", "proof")
    return [
        {"proof": "migrating"},  # texto puro
        seal_marker(DataCipher(bytes(range(64, 96))), MIGRATING),  # chave que este processo não tem
        {
            "proof": DataCipher(KEY_A).encrypt(  # AAD de outro documento
                "empiremuse/data-secrets/migrating/v1", associated_data("global.global", "youtube_data", "proof")
            )
        },
        {"proof": DataCipher(KEY_A).encrypt("outro-rotulo", marker_aad)},
        {},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "marker", _forged_markers(), ids=["texto-puro", "outra-chave", "outro-aad", "outro-rotulo", "sem-prova"]
)
async def test_an_unreadable_marker_is_never_trusted_never_overwritten_and_skips_the_migration(marker, caplog):
    """Forjada, de outra chave ou ``_OLD`` retirada antes de recifrá-la: regravá-la com esta chave prenderia o legado restante."""
    old_sealed = _seal_user(DataCipher(KEY_B), "2")
    store = FakeStore({"1": _user(), "2": dict(old_sealed)})
    store.marker = {"_id": "data_secrets_migrated", **marker}
    before = dict(store.marker)

    with caplog.at_level(logging.DEBUG):
        plan = await plan_store(store, DataCipher(KEY_A, KEY_B), primary=True)
        await run_migration([plan], SecretCodec(DataCipher(KEY_A, KEY_B)), sleep=_no_sleep)

    assert plan.trust is None and plans_trust([plan]) is False
    assert store.marker == before  # nunca sobrescrita
    assert store.users["1"]["token"] == RPC_TOKEN and store.users["2"] == old_sealed  # a passada não rodou
    assert "marca de migração inválida ou ilegível" in caplog.text
    _assert_no_secret_in(caplog.text, *(v for v in marker.values()))


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [None, "migrating"], ids=["sem-marca", "marca-migrando-valida"])
async def test_legacy_plaintext_off_never_trusts_plaintext_whatever_the_marker_says(marker):
    store = FakeStore({"1": _user()})
    if marker:
        store.marker = {"_id": "data_secrets_migrated", **seal_marker(DataCipher(KEY_A), MIGRATING)}

    plan = await plan_store(store, DataCipher(KEY_A), primary=True, legacy_plaintext="off")
    await run_migration([plan], SecretCodec(DataCipher(KEY_A)), sleep=_no_sleep)

    assert plan.trust is False and store.users["1"]["token"] == RPC_TOKEN  # nunca cifrou o texto puro
    assert read_marker(DataCipher(KEY_A), store.marker) == (DONE, True)


@pytest.mark.asyncio
async def test_legacy_plaintext_auto_keeps_trusting_a_valid_migrating_marker():
    store = FakeStore({"1": _user()})
    store.marker = {"_id": "data_secrets_migrated", **seal_marker(DataCipher(KEY_A), MIGRATING)}

    plan = await plan_store(store, DataCipher(KEY_A), primary=True, legacy_plaintext="auto")

    assert plan.trust is True


@pytest.mark.asyncio
async def test_missing_marker_with_ciphertext_present_is_not_legacy():
    store = FakeStore({"1": _user(), "2": _seal_user(DataCipher(KEY_A), "2")})

    plan = await plan_store(store, DataCipher(KEY_A), primary=True)

    assert plan.trust is False


@pytest.mark.asyncio
async def test_a_migration_cut_short_resumes_on_the_next_boot_via_the_migrating_marker():
    store = FakeStore({str(i): _user() for i in range(10, 16)})
    first = await plan_store(store, DataCipher(KEY_A), primary=True)
    assert read_marker(DataCipher(KEY_A), store.marker) == (
        MIGRATING,
        True,
    )  # gravada já no plano, antes de o bot gravar algo

    await run_migration([first], SecretCodec(DataCipher(KEY_A)), batch_size=2, max_batches=1, sleep=_no_sleep)
    assert read_marker(DataCipher(KEY_A), store.marker) == (MIGRATING, True)
    second = await plan_store(store, DataCipher(KEY_A), primary=True)  # já há cifrado, mas a marca diz "migrando"
    await run_migration([second], SecretCodec(DataCipher(KEY_A)), sleep=_no_sleep)

    assert first.trust is True and second.trust is True
    assert all(is_encrypted(d["token"]) for d in store.users.values())
    assert read_marker(DataCipher(KEY_A), store.marker) == (DONE, True)


@pytest.mark.asyncio
async def test_rotation_reseals_the_marker_under_the_new_key():
    store = FakeStore({"1": _seal_user(DataCipher(KEY_A), "1")})
    store.marker = {"_id": "data_secrets_migrated", **seal_marker(DataCipher(KEY_A), DONE)}
    rotating = DataCipher(KEY_B, KEY_A)

    plan = await plan_store(store, rotating, primary=True)
    await run_migration([plan], SecretCodec(rotating), sleep=_no_sleep)

    assert plan.trust is False
    assert read_marker(DataCipher(KEY_B), store.marker) == (DONE, True)
    assert all(rotating.is_current(v) for v in (store.users["1"]["token"], store.users["1"]["lastfm"]["sessionkey"]))


@pytest.mark.asyncio
async def test_an_unreadable_marker_store_defers_the_migration_and_trusts_nothing():
    store = FakeStore({"1": _user()}, fail=True)

    plan = await plan_store(store, DataCipher(KEY_A), primary=True)
    store.fail = False
    await run_migration([plan], SecretCodec(DataCipher(KEY_A)), sleep=_no_sleep)

    assert plan.trust is None and plans_trust([plan]) is False
    assert store.users["1"]["token"] == RPC_TOKEN and store.marker is None


# --- recuperação do operador ---------------------------------------------------------------------------------------------------------


def _corrupted_user(database) -> str:
    foreign = _seal_user(DataCipher(KEY_B), "1")  # cifrado por uma chave que se perdeu
    database._connect["global"]["users"].insert_one({"_id": "1", **foreign})
    return foreign["token"]


@pytest.mark.asyncio
async def test_without_the_override_a_value_no_key_reads_blocks_the_boot_and_says_which_field(tmp_path):
    database = _local(tmp_path, DataCipher(KEY_A))
    _corrupted_user(database)

    decision = await boot_check(LocalSecretStore(database), DataCipher(KEY_A))

    assert decision.start is False and ALLOW_UNREADABLE_ENV in decision.detail
    assert "token (chave desconhecida): 1" in decision.detail
    assert "lastfm.sessionkey (chave desconhecida): 1" in decision.detail


def test_the_override_boots_with_a_corrupted_value_and_it_stays_intact_after_a_save(tmp_path, caplog):
    pool = _pool(tmp_path, {KEY_ENV: KEY_A_B64, ALLOW_UNREADABLE_ENV: True})
    stored = _corrupted_user(pool.local_database)
    boot = _Boot()
    try:
        with caplog.at_level(logging.DEBUG):
            started = pool._setup_data_secrets(boot)
            pool.loop.run_until_complete(pool.data_secrets_task)
            database = pool.local_database
            doc = pool.loop.run_until_complete(database.find_doc("1", db_name="users", collection="global"))
            pool.loop.run_until_complete(
                database.update_data("1", {**doc, "custom_prefix": "?"}, db_name="users", collection="global")
            )
    finally:
        pool.loop.close()

    assert started is True and doc["token"] == ""
    name, status, detail = boot.steps[-1]
    assert (name, status) == ("Chave dos dados", "fail") and "token (chave desconhecida): 1" in detail
    raw = _raw(pool.local_database, "1")
    assert raw["token"] == stored and raw["custom_prefix"] == "?"  # preservado, nunca sobrescrito
    _assert_no_secret_in(detail + caplog.text, stored, RPC_TOKEN, SESSION_KEY, KEY_A_B64)


def _load_with(monkeypatch, tmp_path, name: str, value: str):
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setenv("EMPIREMUSE_HOME", str(home))
    monkeypatch.chdir(cwd)
    monkeypatch.delenv(name, raising=False)
    (home / "config.json").write_text(json.dumps({name: value}), encoding="utf-8")
    return config_loader.load_config()[name]


@pytest.mark.parametrize(("value", "expected"), [("1", True), ("true", True), ("0", False), ("", False)])
def test_the_override_is_read_by_the_config_module(monkeypatch, tmp_path, value, expected):
    assert _load_with(monkeypatch, tmp_path, ALLOW_UNREADABLE_ENV, value) is expected


@pytest.mark.parametrize(("value", "expected"), [("", "auto"), ("auto", "auto"), (" OFF ", "off")])
def test_the_legacy_plaintext_mode_is_read_by_the_config_module(monkeypatch, tmp_path, value, expected):
    assert _load_with(monkeypatch, tmp_path, LEGACY_PLAINTEXT_ENV, value) == expected


def test_an_unknown_legacy_plaintext_mode_refuses_to_load(monkeypatch, tmp_path):
    with pytest.raises(Exception, match=LEGACY_PLAINTEXT_ENV):
        _load_with(monkeypatch, tmp_path, LEGACY_PLAINTEXT_ENV, "talvez")
