"""``/discover/...`` (contrato do player, I8): o número nunca sai, os ``refs`` das listas não tiram os da busca, e o apagamento de dados leva
"para você", também o que estava sendo lido (PT-33, PT-35)."""

import asyncio
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest

from empiremuse.api.handlers import DISCOVER_FEATURE, FOR_YOU_FEATURE
from empiremuse.player.discover import CHART_FOR_S, RETRY_AFTER_S, YOURS_FOR_S, Discover
from empiremuse.player.refs import REFS_PER_USER, RefStore
from empiremuse.player.results import Refused
from empiremuse.utils.db import DBModel, LocalDatabase
from empiremuse.utils.erasure import ErasureTombstones
from empiremuse.utils.track_counts import hidden_target
from empiremuse.utils.url_guard import UnsafeUrl
from empiremuse.utils.user_locks import UserLocks
from tests.api.support import ApiTestCase, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, load_spec
from tests.support.live_world import LiveWorld, tune
from tests.support.simulated_loop import simulated_run

pytestmark = pytest.mark.critical

ME, OTHER = 1001, 2002
CHECKER = SpecChecker(load_spec())


def video(n):
    return f"https://www.youtube.com/watch?v=video{n:06d}"


def on_deezer(n, **fields):
    entry = {
        "title": f"Parada {n}",
        "artist": {"name": "Artista"},
        "duration": 200,
        "link": f"https://www.deezer.com/track/{n}",
    }
    return {**entry, "album": {"cover_big": "https://cdn-images.dzcdn.net/images/cover/a/500.jpg"}, **fields}


def on_last_fm(title, artist="Artista", **fields):
    return {
        "name": title,
        "artist": {"name": artist},
        "url": f"https://www.last.fm/music/{artist}/_/{title.replace(' ', '+')}",
        **fields,
    }


class Site:
    """O Deezer e o Last.fm: respostas fixas, os pedidos vistos e, com ``fail``, a falha."""

    def __init__(self):
        self.calls, self.fail, self.meanwhile = [], False, None
        self.chart = [on_deezer(n) for n in range(1, 4)]

    async def _seen(self, *call):
        self.calls.append(call)
        if self.meanwhile is not None:
            await self.meanwhile()
        if self.fail:
            raise OSError("https://ws.audioscrobbler.com/2.0/?user=conta-da-pessoa")

    async def request(self, path, params):
        await self._seen(path)
        return {"data": self.chart}

    async def user_top_tracks(self, user, limit):
        await self._seen("top", user)
        return [on_last_fm("Conhecida"), on_last_fm("Outra")]

    async def get_similar_tracks(self, track, artist):
        await self._seen("similar", track)
        return [on_last_fm("CONHECIDA"), on_last_fm(f"Parecida com {track}", duration="180"), on_last_fm("Repetida")]


class DiscoverCase(ApiTestCase):
    def make_pool(self):
        self.world = LiveWorld((ME, OTHER), dj_role={ME})
        self.site = Site()
        pool = self.world.pool
        pool.bots, pool.deezer, pool.last_fm = [], self.site, self.site
        folder = self.enterContext(TemporaryDirectory())
        pool.database = pool.local_database = LocalDatabase(folder)
        pool.user_locks, pool.erasure_tombstones = UserLocks(), ErasureTombstones(clock=self.clock)
        return pool

    def setUp(self):
        super().setUp()
        self.mine = self.new_session()

    def ask(self, path, session=None):
        response = self.api("GET", f"/discover/{path}", session=session or self.mine)
        CHECKER.check("GET", f"/api/v1/discover/{path}", response)
        return response

    def items(self, path, session=None):
        response = self.ask(path, session)
        assert response.code == 200, response.body
        return body_of(response)["items"]

    def link(self, user_id=ME, account="conta-da-pessoa", key="chave-secreta"):
        doc = {"lastfm": {"username": account, "sessionkey": key, "scrobble": True}}
        saving = self.pool.database.update_data(user_id, doc, db_name=DBModel.users, collection="global")
        self.io_loop.run_sync(lambda: saving)

    def count(self, *times, link=video):
        day = "2026-12-20"
        self.counts._wall_clock = lambda: 1_797_854_400.0  # 2026-12-21 12:00 UTC
        table = self.pool.database._connect["global"]["track_counts"]
        for n, count in enumerate(times):
            song = hidden_target(link(n))
            doc = {"day": day, "source": "youtube", "title": f"Música {n}", "author": "A", "url": song.url, "n": count}
            table.insert_one({**doc, "_id": f"{day}:{song.key}", "duration_ms": 1000})


class DiscoverListsTest(DiscoverCase):
    async def guard_url(self, url, **_):
        if "interno." in url:
            raise UnsafeUrl("interno")

    def test_as_mais_tocadas_saem_na_ordem_sem_o_numero_e_tocam_pelo_ref(self):
        self.count(*[15] * 10, 47, 14)

        rows = self.items("top")
        played = self.api(
            "POST",
            "/player/queue",
            session=self.mine,
            body={"items": [{"ref": rows[0]["ref"]}]},
            headers={"Idempotency-Key": "chave-de-teste-1"},
        )

        assert rows[0]["title"] == "Música 10" and len(rows) == 11
        assert {row["title"] for row in rows} == {f"Música {n}" for n in range(11)}
        assert not any(
            "47" in str(value) for value in rows[0].values() if value != rows[0]["ref"] and value != rows[0]["id"]
        )
        assert played.code == 200, played.body
        assert self.world.player.queue[-1].uri == video(10)

    @pytest.mark.regression
    def test_sem_a_vez_de_conferir_os_links_a_resposta_e_tentar_de_novo(self):
        self.count(*range(15, 26))
        turn = AsyncMock(return_value=Refused("busy", {"reason": "timeout"}))
        with patch.object(self.ctx.discover, "_unsafe_links", turn):
            assert self.ask("top").code == 503
        assert turn.await_args.args[0] == ME

    def test_um_link_guardado_que_leva_a_rede_interna_fica_de_fora(self):
        self.count(*[15] * 11, link=lambda n: f"https://{'interno' if n == 3 else f'artista{n}'}.bandcamp.com/track/a")

        titles = {row["title"] for row in self.items("top")}
        assert len(titles) == 10 and "Música 3" not in titles

    def test_com_poucas_musicas_a_lista_some(self):
        self.count(*[15] * 9)

        assert self.items("top") == []

    def test_a_parada_vale_seis_horas_e_continua_se_o_deezer_falha(self):
        self.site.chart[1:1] = [on_deezer(9, link="https://example.com/9"), {"title": "sem nada"}]
        first = self.ask("chart")
        assert body_of(first)["provider"] == "deezer"
        assert [row["title"] for row in body_of(first)["items"]] == ["Parada 1", "Parada 2", "Parada 3"]

        self.advance(CHART_FOR_S - 1)
        self.mine = self.new_session()
        self.items("chart")
        assert len(self.site.calls) == 1
        self.advance(1)
        self.site.fail = True
        assert len(self.items("chart")) == 3 and len(self.site.calls) == 2

    def test_sem_parada_guardada_a_falha_e_503_e_o_site_descansa(self):
        self.site.fail = True

        assert [self.ask("chart").code for _ in range(3)] == [503] * 3
        assert len(self.site.calls) == 1
        self.site.fail = False
        self.advance(RETRY_AFTER_S)
        assert len(self.items("chart")) == 3

    def test_abrir_as_listas_nao_tira_o_que_a_pessoa_buscou(self):
        searched = self.ctx.player_refs.keep(ME, [tune(f"b{n}") for n in range(REFS_PER_USER)])
        self.site.chart = [on_deezer(n) for n in range(1, 51)]

        refs = [row["ref"] for _ in range(REFS_PER_USER // 50 + 1) for row in self.items("chart")]

        kept = [self.ctx.player_refs.get(ME, ref) is not None for ref in searched]
        assert all(kept)
        assert self.ctx.player_refs.get(ME, refs[0]) is None  # o teto das listas é o delas
        assert self.ctx.player_refs.get(ME, refs[-1]) is not None
        assert self.ctx.player_refs.get(OTHER, refs[-1]) is None


class ForYouTest(DiscoverCase):
    def test_sem_o_vinculo_nada_e_pedido_ao_last_fm(self):
        assert body_of(self.ask("for-you")) == {"provider": "last.fm", "linked": False, "items": []}
        assert (
            self.pool.database._connect["global"][DBModel.users].count_documents({}) == 0
        )  # olhar não cria o documento
        self.link(key="")  # só o nome, sobra de um vínculo desfeito
        assert body_of(self.ask("for-you"))["linked"] is False
        assert self.site.calls == []

    def test_as_parecidas_sem_as_que_a_pessoa_ja_ouve_por_uma_hora(self):
        self.link()

        rows = self.items("for-you")
        assert [(row["title"], row["duration_ms"]) for row in rows] == [
            ("Parecida com Conhecida", 180_000),
            ("Parecida com Outra", 180_000),
            ("Repetida", None),
        ]
        asked = len(self.site.calls)
        self.advance(YOURS_FOR_S - 1)
        self.mine = self.new_session()
        self.items("for-you")
        assert len(self.site.calls) == asked
        self.advance(1)
        self.items("for-you")
        assert len(self.site.calls) == 2 * asked

    def test_desvincular_tira_da_memoria_e_outra_conta_e_lida_de_novo(self):
        self.link()
        self.items("for-you")
        self.link(account="outra-conta")
        self.items("for-you")
        assert [call[1] for call in self.site.calls if call[0] == "top"] == ["conta-da-pessoa", "outra-conta"]

        shown, searched = self.items("for-you")[0]["ref"], self.ctx.player_refs.keep(ME, [tune("b")])[0]
        self.link(account="", key="")
        self.ctx.discover.forget_user(ME)  # o que o desvínculo chama
        assert self.ctx.player_refs.get(ME, shown) is None  # a música já mostrada não entra mais na fila
        assert self.ctx.player_refs.get(ME, searched) is not None
        assert body_of(self.ask("for-you"))["linked"] is False
        assert self.ctx.discover._yours == {}

    def test_a_conta_trocada_durante_a_leitura_nao_guarda_as_musicas_da_antiga(self):
        self.link()

        async def changed():
            if self.site.meanwhile is not None:
                self.site.meanwhile = None
                doc = {"lastfm": {"username": "outra-conta", "sessionkey": "x", "scrobble": True}}
                await self.pool.database.update_data(ME, doc, db_name=DBModel.users, collection="global")
                other = asyncio.ensure_future(self.ctx.discover.for_you(ME, lambda: True))
                await asyncio.sleep(0.01)
                asked.append([call[1] for call in self.site.calls if call[0] == "top"])
                self.ctx.discover.forget_user(ME)  # o que o vínculo novo chama
                await asyncio.wait({other})

        asked = []
        self.site.meanwhile = changed
        self.ask("for-you")

        assert asked == [["conta-da-pessoa", "outra-conta"]]  # o pedido da conta nova não espera o da antiga
        assert all(kept.account == "outra-conta" for kept in self.ctx.discover._yours.values())

    def test_o_vinculo_desfeito_enquanto_ele_e_lido_nao_deixa_nada(self):
        self.link()
        query = self.pool.database.query_data

        async def unlinked_meanwhile(*args, **kwargs):
            found = await query(*args, **kwargs)
            self.ctx.discover.forget_user(ME)
            return found

        with patch.object(self.pool.database, "query_data", unlinked_meanwhile):
            self.items("for-you")

        assert self.ctx.discover._yours == {}

    def test_so_o_link_de_uma_musica_do_last_fm_entra(self):
        self.link()
        bad = ["https://evil.example/music/a", "https://www.last.fm/login", "https://last.fm.evil.example/music/a"]
        bad += ["https://www.last.fm@evil.example/music/a", "http://www.last.fm/music/a", None]
        answer = [on_last_fm(f"Ruim {n}", url=url) for n, url in enumerate(bad)]
        self.site.get_similar_tracks = AsyncMock(return_value=[*answer, on_last_fm("Boa")])

        assert [row["title"] for row in self.items("for-you")] == ["Boa"]

    def test_uma_duracao_absurda_e_desconhecida(self):
        self.link()
        lengths = ["1e300", "inf", "nan", "-5", "86401", "86400"]
        answer = [on_last_fm(f"Música {n}", duration=length) for n, length in enumerate(lengths)]
        self.site.get_similar_tracks = AsyncMock(return_value=answer)

        assert [row["duration_ms"] for row in self.items("for-you")] == [None] * 5 + [86_400_000]

    def test_a_falha_e_503_e_o_log_nao_diz_a_conta(self):
        self.link()
        self.site.fail = True
        with self.assertLogs("empiremuse.player.discover", "WARNING") as seen:
            codes = [self.ask("for-you").code for _ in range(2)]

        assert codes == [503, 503] and len(self.site.calls) == 1
        assert "conta-da-pessoa" not in "".join(seen.output)

    def test_o_apagamento_de_dados_e_o_hardreset_limpam_para_voce(self):
        for clean in (lambda: self.store.destroy_user(str(ME)), self.store.forget_all):
            self.link()
            self.link(OTHER)
            self.mine, theirs = self.new_session(), self.new_session(user_id=str(OTHER))
            refs = [row["ref"] for row in self.items("for-you")]
            self.items("for-you", theirs)
            clean()

            assert ME not in self.ctx.discover._yours
            assert self.ctx.player_refs.get(ME, refs[0]) is None
        assert self.ctx.discover._yours == {}

    def test_o_apagamento_durante_a_leitura_nao_deixa_nada(self):
        self.link()

        async def erased():
            self.site.meanwhile = None
            self.pool.erasure_tombstones.mark(ME)
            self.store.destroy_user(str(ME))
            await asyncio.sleep(0)

        self.site.meanwhile = erased
        response = self.ask("for-you")

        assert (response.code, error_code(response)) == (401, "session_expired")
        assert self.ctx.discover._yours == {} and self.ctx.player_refs._lists == {}


def test_para_voce_sai_da_memoria_quando_a_hora_acaba_sem_ninguem_pedir(tmp_path):
    async def scene():
        loop = asyncio.get_running_loop()
        site, database = Site(), LocalDatabase(str(tmp_path))
        doc = {"lastfm": {"username": "conta", "sessionkey": "x", "scrobble": True}}
        await database.update_data(ME, doc, db_name=DBModel.users, collection="global")
        pool = NS(last_fm=site, database=database, erasure_tombstones=ErasureTombstones(clock=loop.time))
        discover = Discover(pool, None, RefStore(loop.time), None, clock=loop.time)
        await discover.for_you(ME, lambda: True)
        kept = []
        for wait in (YOURS_FOR_S - 1, 2):
            await asyncio.sleep(wait)
            kept.append(list(discover._yours))
        return kept

    assert simulated_run(scene()) == [[ME], []]


class DiscoverRoutesTest(DiscoverCase):
    def test_o_limite_e_das_tres_juntas_e_de_cada_pessoa(self):
        codes = [self.ask(path).code for path in ("top", "chart", "for-you") * 10]

        assert set(codes) == {200}
        assert self.ask("top").code == 429
        assert self.ask("top", self.new_session(user_id=str(OTHER))).code == 200

    def test_o_banco_fora_e_503(self):
        async def broken(*args, **kwargs):
            raise OSError

        self.link()
        self.pool.database.query_data = self.pool.database.get_data = broken

        assert [error_code(self.ask(path)) for path in ("top", "for-you")] == ["bot_unavailable"] * 2

    def test_as_features_dizem_o_que_esta_ligado(self):
        def switched():
            features = body_of(self.api("GET", "/meta"))["features"]
            return [name for name in (DISCOVER_FEATURE, FOR_YOU_FEATURE) if name in features]

        self.pool.bots = [NS(application_id=1, is_ready=lambda: False)]
        assert switched() == [DISCOVER_FEATURE, FOR_YOU_FEATURE]
        self.pool.last_fm = None
        assert switched() == [DISCOVER_FEATURE]
