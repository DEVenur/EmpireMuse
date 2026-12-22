"""S-59: o apagamento marca as faixas da pessoa nas sessões do player gravadas (JSON, ``.bak`` e cópia no MongoDB), sob a vez da sessão.

Uma sessão que a subida não retomou (servidor indisponível, canal sem permissão) fica gravada; a próxima subida é outro processo, sem
sepultura nem conjunto da subida, e só a marca gravada impede que as faixas voltem ligadas à pessoa.
"""

import asyncio
import copy

import pytest

from empiremuse.cogs import player_resume
from empiremuse.rules.erasure import ErasureStatus
from empiremuse.utils.client import BotPool
from empiremuse.utils.music import session_store
from empiremuse.utils.music.models.next_song import FORGOTTEN
from tests.support.erasure_world import ALVO, montar_mundo
from tests.support.formatos_reais import BOT_ID, SERVIDOR, MongoEmMemoria, cog_de_sessoes, faixa_youtube
from tests.support.sessoes import sessao_minima

pytestmark = [pytest.mark.asyncio, pytest.mark.critical, pytest.mark.regression]

OUTRO = 1100000000000000099
OUTRO_SERVIDOR = 1100000000000000077
KEY = "player_sessions"


def info(n: int, requester: int) -> dict:
    faixa = faixa_youtube(n, requester=requester)
    dados = copy.deepcopy(faixa.info)
    dados["id"] = faixa.id
    return dados


def sessao(guild_id: int = SERVIDOR, *, extra_queue=()) -> dict:
    return sessao_minima(
        _id=guild_id,
        queue=[info(0, ALVO), info(1, OUTRO), *extra_queue],
        played=[info(2, ALVO)],
        queue_autoplay=[info(3, OUTRO)],
        failed_tracks=[info(4, ALVO)],
    )


def sem_marcas(dados: dict) -> dict:
    limpo = copy.deepcopy(dados)
    for chave in player_resume.SESSION_TRACK_LISTS:
        for faixa in limpo[chave]:
            faixa["extra"].pop(FORGOTTEN, None)
    return limpo


def marcadas(dados: dict) -> dict[int, bool]:
    """Número da faixa -> marcada, em todas as listas que a retomada lê."""
    return {
        int(faixa["identifier"][2:]): bool(faixa["extra"].get(FORGOTTEN))
        for chave in player_resume.SESSION_TRACK_LISTS
        for faixa in dados[chave]
    }


ESPERADO = {0: True, 1: False, 2: True, 3: False, 4: True}


class Mundo:
    def __init__(self, kind, monkeypatch, tmp_path):
        monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path / "runtime"))
        self.mongo = MongoEmMemoria() if kind == "mongo" else None
        self.cog = cog_de_sessoes(mongo=self.mongo)
        self.mundo = montar_mundo(tmp_path, passada2_livre=True)
        self.mundo.pool.get_all_bots = lambda: [self.cog.bot]

    async def gravar(self, dados: dict) -> None:
        # cópia local: lida na subida (e migrada) também com MongoDB
        await self.cog.save_session_local(dados["_id"], dados)
        if self.mongo is not None:
            await self.cog.save_session_mongo(dados["_id"], dados)

    async def lidas(self) -> list[dict]:
        """Todas as cópias guardadas que a retomada (ou a migração da subida) lê, mais a ``.bak``."""
        copias = list(session_store.read_local_sessions(BOT_ID))
        if self.mongo is not None:
            copias += await session_store.read_mongo_sessions(self.mongo, str(BOT_ID))
        for guild_id in sorted({dados["_id"] for dados in copias}):
            bak = session_store.sessions_dir(BOT_ID) / f"{guild_id}.json.bak"
            copias.append(session_store.decode_session(bak.read_bytes(), expected_id=guild_id))
        return copias

    async def apagar(self):
        return await self.mundo.service.erase_user(ALVO, source="slash")


@pytest.fixture(params=["file", "mongo"])
def kind(request):
    return request.param


async def test_a_stored_session_not_resumed_comes_back_marked_after_the_erasure(kind, monkeypatch, tmp_path):
    mundo = Mundo(kind, monkeypatch, tmp_path)
    vizinho = sessao_minima(_id=OUTRO_SERVIDOR, queue=[info(5, OUTRO)])
    await mundo.gravar(sessao())
    await mundo.gravar(vizinho)
    arquivo_vizinho = session_store.sessions_dir(BOT_ID) / f"{OUTRO_SERVIDOR}.json"
    antes_vizinho = arquivo_vizinho.read_bytes()
    referencia = sem_marcas(next(d for d in session_store.read_local_sessions(BOT_ID) if d["_id"] == SERVIDOR))

    relatorio = await mundo.apagar()

    copias = [dados for dados in await mundo.lidas() if dados["_id"] == SERVIDOR]
    assert relatorio.status is ErasureStatus.OK
    assert relatorio.counts[KEY] == len(copias) == (3 if kind == "mongo" else 2)
    for dados in copias:
        assert marcadas(dados) == ESPERADO  # só as faixas dela; as dos outros seguem como estavam
        assert sem_marcas(dados) == referencia  # o resto da sessão não muda
    assert arquivo_vizinho.read_bytes() == antes_vizinho  # sessão sem faixas dela não é regravada
    # a próxima subida (processo novo, sem sepultura) monta as faixas com a marca
    faixas, _ = BotPool.process_track_cls(None, copias[0]["queue"] + copias[0]["played"])
    assert [bool(faixa.info["extra"].get(FORGOTTEN)) for faixa in faixas] == [True, False, True]


async def test_a_save_in_progress_finishes_first_and_loses_nothing(kind, monkeypatch, tmp_path):
    mundo = Mundo(kind, monkeypatch, tmp_path)
    await mundo.gravar(sessao())

    async with player_resume.session_lock(BOT_ID, SERVIDOR):  # uma gravação na vez da sessão
        apagamento = asyncio.create_task(mundo.apagar())
        for _ in range(50):
            await asyncio.sleep(0)
        assert not apagamento.done()
        await mundo.gravar(sessao(extra_queue=[info(6, OUTRO), info(7, ALVO)]))
    relatorio = await apagamento

    assert relatorio.status is ErasureStatus.OK
    for dados in await mundo.lidas():
        assert marcadas(dados) == {**ESPERADO, 6: False, 7: True}


async def test_a_write_failure_is_reported_and_the_session_stays_whole(kind, monkeypatch, tmp_path):
    mundo = Mundo(kind, monkeypatch, tmp_path)
    await mundo.gravar(sessao())
    antes = await mundo.lidas()

    def falha(*_args, **_kwargs):
        raise OSError("disco cheio")

    async def falha_mongo(**_kwargs):
        raise OSError("sem conexão")

    monkeypatch.setattr(session_store, "write_private_atomic", falha)
    if mundo.mongo is not None:
        mundo.mongo.update_data = falha_mongo

    relatorio = await mundo.apagar()

    assert relatorio.status is ErasureStatus.PARTIAL and KEY in relatorio.failed
    assert await mundo.lidas() == antes  # nada pela metade: a sessão segue legível e inteira
