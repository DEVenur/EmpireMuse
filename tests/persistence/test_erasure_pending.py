"""A pendência de apagamento guardada no banco local: sai só quando nenhum passo falta, em todos os bots, e a próxima subida refaz só
os passos que faltam (nunca o apagamento inteiro, que levaria o que a pessoa criou depois). Bancos TinyMongo reais, bots e relógio falsos.
"""

import asyncio
import itertools
import logging
from types import SimpleNamespace

import pytest

from empiremuse.rules.erasure import ERASURE_STEPS, MEMORY_KEY, PLAYER_SESSIONS_KEY, pending_steps
from empiremuse.utils.erasure import ErasureBusy, _Snapshot
from empiremuse.utils.erasure_pending import RESUME_LOGIN_MAX_S, RESUME_LOGIN_POLL_S, RESUME_MAX_BOOTS
from tests.support.erasure_world import ALVO, BOT, existe, gravar, gravar_usuario, montar_mundo

pytestmark = pytest.mark.critical

LOGGER = "empiremuse.utils.erasure"
FULL = {"source": "slash", "owner_id": None, "grant_id": None, "steps": None, "boots": 0}


@pytest.fixture
def mundos(tmp_path, monkeypatch):
    """Cada chamada é um processo novo sobre os mesmos bancos; as sessões no MongoDB passam pela marcação falsa ``marcados``."""
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path / "runtime"))
    criados, marcados, falhar = [], [], []

    async def marcar(bot, user_id):
        if falhar:
            raise RuntimeError("banco do bot fora")
        marcados.append((bot.user.id, user_id))  # sem login, ``bot.user`` é None e o passo falha como o de verdade
        return 1

    monkeypatch.setattr("empiremuse.cogs.player_resume.forget_in_mongo_sessions", marcar)

    def novo(*, pronto: bool = True):
        mundo = montar_mundo(tmp_path)
        bot = SimpleNamespace(config={"MONGO": "x"}, user=SimpleNamespace(id=BOT) if pronto else None)
        mundo.pool.get_all_bots = lambda: [bot]
        criados.append(mundo)
        return mundo

    novo.marcados, novo.falhar = marcados, falhar
    yield novo
    for mundo in criados:
        for tarefa in list(mundo.service._tasks):
            tarefa.cancel()


async def semear(mundo) -> None:
    await gravar_usuario(mundo, ALVO, token="T" * 50)
    await gravar(mundo, "global", "radio_user", ALVO, {"rev": 1, "filters": ["n1"]})


async def pendencia(mundo):
    return await mundo.local.find_doc(ALVO, db_name="pending", collection="erasure")


def quebrar_radio_user(mundo, monkeypatch) -> None:
    original = mundo.database.delete_data

    async def delete_data(id_, db_name, collection):
        if db_name == "radio_user":
            raise RuntimeError("radio_user fora")
        return await original(id_, db_name=db_name, collection=collection)

    monkeypatch.setattr(mundo.database, "delete_data", delete_data)


def desligar_no_meio(mundo, monkeypatch) -> list:
    """O desligamento começa durante o passo 3 (ao apagar ``global.users``)."""
    original, drenos = mundo.database.delete_data, []

    async def delete_data(id_, db_name, collection):
        if db_name == "users" and not drenos:
            drenos.append(asyncio.ensure_future(mundo.service.drain()))
            await asyncio.sleep(0)  # só cede a vez: ``drain`` marca o desligamento
        return await original(id_, db_name=db_name, collection=collection)

    monkeypatch.setattr(mundo.database, "delete_data", delete_data)
    return drenos


def login_que_nunca_chega(mundo) -> list:
    """Cada espera pelo login anda o relógio falso; a passada 2 continua presa no portão do mundo."""
    esperas, portao = [], mundo.service._sleep

    async def dormir(segundos):
        if segundos != RESUME_LOGIN_POLL_S:
            return await portao(segundos)
        esperas.append(segundos)
        if len(esperas) > 100:
            raise AssertionError("a espera pelo login não tem prazo")
        mundo.relogio.avancar(60)

    mundo.service._sleep = dormir
    return esperas


async def retomar(mundo) -> None:
    await mundo.service.resume_pending()
    if mundo.service._resume_task is not None:
        await mundo.service._resume_task


# ------------------------------------------------------------------------------------------------ o invariante, em todos os estados


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("modo", "parcial", "pronto", "desligando"),
    list(itertools.product(["live", "resume"], [False, True], [True, False], [False, True])),
)
async def test_the_marker_keeps_exactly_the_missing_steps_and_the_next_boot_reruns_only_them(
    mundos, monkeypatch, modo, parcial, pronto, desligando
):
    mundo = mundos(pronto=pronto)
    await semear(mundo)
    if parcial:
        quebrar_radio_user(mundo, monkeypatch)
    drenos = desligar_no_meio(mundo, monkeypatch) if desligando else []
    login_que_nunca_chega(mundo)

    if modo == "live":
        await mundo.service.erase_user(ALVO, source="slash")
    else:
        await mundo.service.pending.save(ALVO, dict(FULL))
        await retomar(mundo)
    await asyncio.gather(*drenos)

    faltam = {"radio_user"} if parcial else set()
    faltam |= set() if pronto else {PLAYER_SESSIONS_KEY}
    assert not await existe(mundo, "global", "users", ALVO)
    doc = await pendencia(mundo)
    if not faltam:
        assert doc is None
    else:
        conta = modo == "resume" and not desligando and (pronto or parcial)  # sem login, só falta de outro passo conta
        assert (doc["steps"], doc["boots"]) == (sorted(faltam), int(conta))

    # a próxima subida, com tudo de pé, depois de a pessoa ter criado dados de novo
    seguinte = mundos(pronto=True)
    await semear(seguinte)
    mundos.marcados.clear()
    await retomar(seguinte)

    assert await pendencia(seguinte) is None
    assert await existe(seguinte, "global", "users", ALVO)  # nunca faltou: o que é novo fica
    assert await existe(seguinte, "global", "radio_user", ALVO) is ("radio_user" not in faltam)
    assert bool(mundos.marcados) is (PLAYER_SESSIONS_KEY in faltam)


# ------------------------------------------------------------------------------------------------ um teste por achado


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_live_partial_erasure_keeps_the_marker_with_the_failed_step(mundos, monkeypatch):
    mundo = mundos()
    await semear(mundo)
    quebrar_radio_user(mundo, monkeypatch)

    relatorio = await mundo.service.erase_user(ALVO, source="slash")

    assert relatorio.failed == ("radio_user",)
    doc = await pendencia(mundo)
    assert (doc["steps"], doc["boots"], doc["source"]) == (["radio_user"], 0, "slash")


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_new_erasure_resets_an_old_sessions_only_marker_to_a_full_one(mundos, monkeypatch):
    mundo = mundos()
    await semear(mundo)
    velha = {"source": "slash", "sessions_only": True, "boots": 2}  # a marca de antes de ``steps``
    await mundo.local.update_data(ALVO, velha, db_name="pending", collection="erasure", cached=False)
    entrou = asyncio.Event()

    async def preso(_user_id):
        entrou.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(mundo.service, "_snapshot", preso)
    tarefa = asyncio.create_task(mundo.service.erase_user(ALVO, source="slash"))
    await entrou.wait()
    doc = await pendencia(mundo)
    assert pending_steps(doc) == ERASURE_STEPS and doc["boots"] == 0
    tarefa.cancel()  # o desligamento corta o pedido novo
    await asyncio.gather(tarefa, return_exceptions=True)

    seguinte = mundos()
    await retomar(seguinte)

    assert not await existe(seguinte, "global", "users", ALVO)
    assert not await existe(seguinte, "global", "radio_user", ALVO)
    assert await pendencia(seguinte) is None


@pytest.mark.asyncio
@pytest.mark.regression
async def test_with_every_bot_up_a_sessions_only_failure_never_reruns_the_rest_and_is_never_given_up(mundos, caplog):
    mundo = mundos()
    await semear(mundo)
    await mundo.service.pending.save(ALVO, dict(FULL))
    mundos.falhar.append(True)

    await retomar(mundo)
    assert (await pendencia(mundo))["steps"] == [PLAYER_SESSIONS_KEY]

    with caplog.at_level(logging.ERROR, logger=LOGGER):
        for subida in range(2, RESUME_MAX_BOOTS + 2):
            seguinte = mundos()
            await semear(seguinte)  # o que a pessoa criou depois
            await retomar(seguinte)
            assert await existe(seguinte, "global", "users", ALVO)
            assert (await pendencia(seguinte))["boots"] == subida
    assert "segue parcial" in caplog.text

    mundos.falhar.clear()
    final = mundos()
    await retomar(final)
    assert await pendencia(final) is None and await existe(final, "global", "users", ALVO)


@pytest.mark.asyncio
@pytest.mark.regression
async def test_the_login_wait_logs_a_shutdown_and_keeps_the_marker(mundos, caplog):
    mundo = mundos(pronto=False)
    await semear(mundo)
    await mundo.service.pending.save(ALVO, dict(FULL))
    login_que_nunca_chega(mundo)

    await mundo.service.resume_pending()
    await mundo.service.drain()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await mundo.service._resume_task

    assert "1 pendências ficam para a próxima subida" in caplog.text
    assert str(ALVO) not in caplog.text
    assert await existe(mundo, "global", "users", ALVO)
    assert pending_steps(await pendencia(mundo)) == ERASURE_STEPS


@pytest.mark.asyncio
@pytest.mark.regression
async def test_the_login_wait_has_a_deadline_and_then_keeps_only_the_sessions_step(mundos, caplog):
    mundo = mundos(pronto=False)
    await semear(mundo)
    await mundo.service.pending.save(ALVO, dict(FULL))
    esperas = login_que_nunca_chega(mundo)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await retomar(mundo)

    assert len(esperas) == RESUME_LOGIN_MAX_S // 60
    assert "sem login" in caplog.text
    assert not await existe(mundo, "global", "users", ALVO)
    doc = await pendencia(mundo)
    assert (doc["steps"], doc["boots"]) == ([PLAYER_SESSIONS_KEY], 0)


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_resume_waiting_for_the_user_lock_does_not_run_after_the_shutdown(mundos):
    mundo = mundos()
    await semear(mundo)
    await mundo.service.pending.save(ALVO, dict(FULL))

    async with mundo.pool.user_locks.lock(ALVO):
        tarefa = asyncio.create_task(mundo.service.resume_pending())
        for _ in range(5):
            await asyncio.sleep(0)  # só cede a vez: a retomada para no lock
        await mundo.service.drain()
    await tarefa

    assert await existe(mundo, "global", "users", ALVO)
    assert pending_steps(await pendencia(mundo)) == ERASURE_STEPS


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_shutdown_during_the_marker_read_waits_for_it_and_erases_nothing(mundos, monkeypatch):
    mundo = mundos()
    await semear(mundo)
    await mundo.service.pending.save(ALVO, dict(FULL))
    original, lendo, solta = mundo.local.find_doc, asyncio.Event(), asyncio.Event()

    async def find_doc(id_, *, db_name, collection):
        if db_name == "pending":
            lendo.set()
            await solta.wait()
        return await original(id_, db_name=db_name, collection=collection)

    monkeypatch.setattr(mundo.local, "find_doc", find_doc)
    retomada = asyncio.create_task(mundo.service.resume_pending())
    await lendo.wait()
    dreno = asyncio.create_task(mundo.service.drain())
    await asyncio.sleep(0)  # só cede a vez
    assert not dreno.done()  # a leitura conta como em andamento
    solta.set()
    await asyncio.gather(dreno, retomada)

    assert await existe(mundo, "global", "users", ALVO)
    assert pending_steps(await original(ALVO, db_name="pending", collection="erasure")) == ERASURE_STEPS


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_failed_snapshot_does_not_put_the_verified_users_step_back_in_the_marker(mundos, monkeypatch):
    mundo = mundos()
    await semear(mundo)

    async def sem_impressoes(_user_id):
        return _Snapshot(b"s" * 16, {}, ok=False)  # o documento não pôde ser lido para a passada 2

    monkeypatch.setattr(mundo.service, "_snapshot", sem_impressoes)
    relatorio = await mundo.service.erase_user(ALVO, source="slash")

    assert relatorio.failed == ("users",)  # o relatório segue dizendo que não dá para garantir
    assert not await existe(mundo, "global", "users", ALVO)
    assert await pendencia(mundo) is None


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_bot_that_did_not_start_still_counts_the_boot_when_another_step_is_missing(mundos, monkeypatch):
    mundo = mundos()
    await semear(mundo)
    await mundo.service.pending.save(ALVO, dict(FULL))
    mundo.pool.failed_bots, mundo.pool.config = {"BOT": "token"}, {"MONGO": "x"}
    quebrar_radio_user(mundo, monkeypatch)

    await retomar(mundo)

    doc = await pendencia(mundo)
    assert (doc["steps"], doc["boots"]) == (["player_sessions", "radio_user"], 1)


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_new_erasure_whose_full_marker_cannot_be_written_erases_nothing(mundos, monkeypatch):
    mundo = mundos()
    await semear(mundo)
    await mundo.service.pending.save(ALVO, {**FULL, "steps": [PLAYER_SESSIONS_KEY]})  # uma anterior, mais estreita

    async def fora(*_args, **_kwargs):
        raise OSError("disco cheio")

    monkeypatch.setattr(mundo.local, "update_data", fora)
    with pytest.raises(ErasureBusy):
        await mundo.service.erase_user(ALVO, source="slash")

    assert await existe(mundo, "global", "users", ALVO)


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_partial_whose_marker_update_fails_keeps_the_wider_full_marker(mundos, monkeypatch, caplog):
    mundo = mundos()
    await semear(mundo)
    quebrar_radio_user(mundo, monkeypatch)
    original, gravacoes = mundo.local.update_data, []

    async def so_a_primeira(*args, **kwargs):
        gravacoes.append(args)
        if len(gravacoes) > 1:
            raise OSError("disco cheio")
        return await original(*args, **kwargs)

    monkeypatch.setattr(mundo.local, "update_data", so_a_primeira)
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        await mundo.service.erase_user(ALVO, source="slash")

    assert len(gravacoes) > 1  # a pendência inteira gravou; as estreitas que vieram depois, não
    assert pending_steps(await pendencia(mundo)) == ERASURE_STEPS
    assert "fica a anterior" in caplog.text


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_refused_erasure_leaves_no_tombstone_and_gives_back_the_global_slot(mundos, monkeypatch, caplog):
    mundo = mundos()
    await semear(mundo)

    async def fora(*_args, **_kwargs):
        raise OSError("disco cheio")

    monkeypatch.setattr(mundo.local, "update_data", fora)
    with caplog.at_level(logging.WARNING, logger=LOGGER), pytest.raises(ErasureBusy):
        await mundo.service.erase_user(ALVO, source="slash")

    sepulturas = mundo.pool.erasure_tombstones
    assert not sepulturas.erased_for_resume(ALVO) and not sepulturas.stale(ALVO, mundo.relogio())
    assert mundo.service._global_runs == []
    assert [r.levelno for r in caplog.records if "pendência não gravada" in r.getMessage()] == [
        logging.WARNING,
        logging.ERROR,
    ]


@pytest.mark.asyncio
@pytest.mark.regression
async def test_a_finished_erasure_whose_marker_cannot_be_removed_is_never_rerun(mundos, monkeypatch):
    mundo = mundos()
    await semear(mundo)

    async def fora(*_args, **_kwargs):
        raise OSError("disco cheio")

    monkeypatch.setattr(mundo.local, "delete_data", fora)
    relatorio = await mundo.service.erase_user(ALVO, source="slash")
    assert relatorio.failed == () and (await pendencia(mundo))["steps"] == []

    seguinte = mundos()
    await semear(seguinte)  # o que a pessoa criou depois
    await retomar(seguinte)

    assert await existe(seguinte, "global", "users", ALVO)
    assert await existe(seguinte, "global", "radio_user", ALVO)
    assert not seguinte.pool.erasure_tombstones.erased_for_resume(ALVO)
    assert await pendencia(seguinte) is None


@pytest.mark.asyncio
@pytest.mark.regression
@pytest.mark.parametrize("modo", ["live", "resume"])
async def test_a_run_cut_after_users_is_verified_never_reruns_users_on_the_next_boot(mundos, monkeypatch, modo):
    mundo = mundos()
    await semear(mundo)
    marcando = asyncio.Event()

    async def preso(_bot, _user_id):
        if marcando.is_set():  # a subida seguinte marca normalmente
            return 1
        marcando.set()  # a espera seguinte: as sessões do bot no MongoDB
        await asyncio.Event().wait()

    monkeypatch.setattr("empiremuse.cogs.player_resume.forget_in_mongo_sessions", preso)
    if modo == "live":
        tarefa = asyncio.create_task(mundo.service.erase_user(ALVO, source="slash"))
    else:
        await mundo.service.pending.save(ALVO, dict(FULL))
        tarefa = asyncio.create_task(mundo.service.resume_pending())
    await marcando.wait()
    tarefa.cancel()  # a queda no meio
    await asyncio.gather(tarefa, return_exceptions=True)
    assert (await pendencia(mundo))["steps"] == [MEMORY_KEY, PLAYER_SESSIONS_KEY]

    seguinte = mundos()
    await semear(seguinte)  # o perfil recriado antes da retomada
    await retomar(seguinte)

    assert await existe(seguinte, "global", "users", ALVO)
    assert await existe(seguinte, "global", "radio_user", ALVO)
    assert await pendencia(seguinte) is None


# ------------------------------------------------------------------------------------------------ leitura da pendência


@pytest.mark.parametrize(
    ("marca", "passos"),
    [
        ({"source": "slash"}, ERASURE_STEPS),
        ({"sessions_only": True}, frozenset({PLAYER_SESSIONS_KEY})),
        ({"sessions_only": True, "steps": None}, ERASURE_STEPS),
        ({"steps": ["radio_user", "player_sessions"]}, frozenset({"radio_user", PLAYER_SESSIONS_KEY})),
        ({"steps": ["desconhecido"]}, ERASURE_STEPS),
        ({"steps": "users"}, ERASURE_STEPS),
        ({"steps": []}, frozenset()),  # terminada, com a remoção que falhou
    ],
)
def test_pending_steps_reads_new_legacy_and_malformed_markers(marca, passos):
    assert pending_steps(marca) == passos
