"""``/discover/...`` (contrato do player, I8 e I8b): o número nunca sai, os ``refs`` das listas não tiram os da busca e são de quem pediu, e o
apagamento de dados os leva (PT-33, PT-35)."""

import asyncio
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest

from empiremuse.api.handlers import DISCOVER_FEATURE, MIXES_FEATURE, SIMILAR_FEATURE
from empiremuse.player.discover import CHART_FOR_S, RETRY_AFTER_S, deezer_item
from empiremuse.player.mixes import Mix, Shelf
from empiremuse.player.refs import REFS_PER_USER
from empiremuse.player.results import Refused
from empiremuse.utils.db import LocalDatabase
from empiremuse.utils.deezer_gate import REST_S, DeezerDown, DeezerGate
from empiremuse.utils.radio.lastfm_feed import LastFmUnavailable
from empiremuse.utils.track_counts import hidden_target
from empiremuse.utils.url_guard import UnsafeUrl, ensure_public_url
from tests.api.support import ApiTestCase, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, load_spec
from tests.support.live_world import LiveWorld, tune
from tests.support.taste_world import TasteWorld, deezer_song

pytestmark = pytest.mark.critical

ME, OTHER = 1001, 2002
CHECKER = SpecChecker(load_spec())


def video(n):
    return f"https://www.youtube.com/watch?v=video{n:06d}"


def on_deezer(n, **fields):
    entry = {
        "id": n,
        "title": f"Parada {n}",
        "artist": {"id": 7, "name": "Artista"},
        "duration": 200,
    }
    return {**entry, "album": {"cover_big": "https://cdn-images.dzcdn.net/images/cover/a/500.jpg"}, **fields}


class Site:
    """O Deezer: resposta fixa, os pedidos vistos e, com ``fail``, a falha."""

    def __init__(self):
        self.calls, self.fail = [], False
        self.chart = [on_deezer(n) for n in range(1, 4)]

    async def request(self, path, params):
        self.calls.append(path)
        if self.fail:
            raise TimeoutError
        return {"data": self.chart}


class HomeWorld(TasteWorld, LiveWorld):
    """A call de verdade com o gosto dela, para "Parecidas"."""


class DiscoverCase(ApiTestCase):
    def make_pool(self):
        self.world = HomeWorld("Agora", people=(ME, OTHER), dj_role={ME}, similar={"Agora": ["P0", "P1", "P2"]})
        self.site = Site()
        pool = self.world.pool
        pool.bots, pool.deezer_gate = [], DeezerGate(self.site.request, clock=lambda: self.world.now)
        folder = self.enterContext(TemporaryDirectory())
        pool.database = pool.local_database = LocalDatabase(folder)
        return pool

    def setUp(self):
        super().setUp()
        self.mine = self.new_session()

    def ask(self, path, session=None):
        response = self.api("GET", f"/discover/{path}", session=session or self.mine)
        CHECKER.check("GET", f"/api/v1/discover/{'mixes/{id}' if path.startswith('mixes/') else path}", response)
        return response

    def items(self, path, session=None):
        response = self.ask(path, session)
        assert response.code == 200, response.body
        return body_of(response)["items"]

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

    @pytest.mark.regression
    def test_top_reaproveita_so_dns_aprovado_por_um_minuto(self):
        self.count(*range(15, 26))
        replies = iter([["93.184.215.14"], ["127.0.0.1"], ["93.184.215.14"]])

        def lookup(host, port):
            answer = asyncio.get_running_loop().create_future()
            answer.set_result(next(replies))
            return answer

        guard = AsyncMock(wraps=ensure_public_url)
        with patch.multiple(self.ctx.player_search, _guard=guard, _saved_lookup=lookup):
            assert len(self.items("top")) == 11
            self.clock.advance(59)
            assert len(self.items("top")) == 11
            assert guard.await_count == 2
            self.clock.advance(1)
            assert self.items("top") == []
            assert len(self.items("top")) == 11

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
        self.site.chart[1:1] = [on_deezer(9, id="nove"), {"title": "sem nada"}]
        first = self.ask("chart")
        assert body_of(first)["provider"] == "deezer"
        assert [row["title"] for row in body_of(first)["items"]] == ["Parada 1", "Parada 2", "Parada 3"]

        self.advance(CHART_FOR_S - 1)
        self.mine = self.new_session()
        self.items("chart")
        assert self.site.calls == ["playlist/1111141961/tracks"]  # a do Brasil, em qualquer host
        self.advance(1)
        self.site.fail = True
        assert len(self.items("chart")) == 3 and len(self.site.calls) == 2

    def test_sem_parada_guardada_a_falha_e_503_e_o_site_descansa(self):
        self.site.fail = True

        assert [self.ask("chart").code for _ in range(3)] == [503] * 3
        assert len(self.site.calls) == 1
        self.site.fail = False
        self.advance(RETRY_AFTER_S)
        self.world.now += REST_S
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


class HomeListsTest(DiscoverCase):
    def shelve(self, count=16):
        songs = [
            deezer_item(
                deezer_song(f"M{n}")._replace(cover=f"https://cdn-images.dzcdn.net/images/cover/{n // 2}/x.jpg")
            )
            for n in range(count)
        ]
        self.ctx.mixes._shown = Shelf("2026-12-21", {"rock": Mix("rock", tuple(songs))})

    def test_as_parecidas_dizem_de_que_musica_partem_e_tocam_pelo_ref(self):
        body = body_of(self.ask("similar"))

        assert body["provider"] == "last.fm"
        assert body["seed"] == {"track_id": self.world.player.current.unique_id, "title": "Música Agora"}
        assert [row["title"] for row in body["items"]] == ["P0", "P1", "P2"]
        assert self.ctx.player_refs.get(ME, body["items"][0]["ref"]).single_title == "P0"

    def test_fora_da_call_ou_na_call_de_outro_servidor_a_secao_nao_existe(self):
        nothing = {"provider": "deezer", "seed": None, "items": []}

        assert body_of(self.ask("similar", self.new_session(user_id="3003"))) == nothing
        assert body_of(self.ask("similar", self.new_activity_session(guild_id=77))) == nothing
        assert self.world.asked == []

    def test_so_com_as_duas_fontes_fora_e_503(self):
        self.world.lastfm = LastFmUnavailable()
        assert body_of(self.ask("similar"))["provider"] == "deezer"

        self.pool.similar_songs.forget_all()
        self.pool.deezer_songs.artist_of = AsyncMock(side_effect=DeezerDown)
        assert error_code(self.ask("similar")) == "bot_unavailable"

    def test_os_mixes_saem_com_as_capas_e_cada_um_com_as_musicas(self):
        assert body_of(self.ask("mixes"))["items"] == []
        self.shelve()

        body = body_of(self.ask("mixes"))
        (card,) = body["items"]
        mix = body_of(self.ask("mixes/rock"))

        assert (body["day"], card["id"], card["count"], card["duration_ms"]) == ("2026-12-21", "rock", 16, 16 * 200_000)
        covers = [self.ctx.player_refs.get(ME, ref).single_title for ref in card["cover_refs"]]
        assert covers == ["M0", "M2", "M4", "M6"]  # quatro capas diferentes
        assert (mix["id"], mix["day"], [row["title"] for row in mix["items"]]) == (
            "rock",
            "2026-12-21",
            [f"M{n}" for n in range(16)],
        )

    def test_um_genero_sem_mix_hoje_e_404(self):
        self.shelve()

        assert [self.ask(f"mixes/{genre}").code for genre in ("pagode", "nao_existe")] == [404, 404]
        assert self.api("GET", "/discover/mixes/Rock%201", session=self.mine).code == 404

    def test_o_apagamento_de_dados_leva_os_refs_e_o_hardreset_tambem_os_mixes(self):
        self.shelve()
        theirs = self.new_session(user_id=str(OTHER))
        mine, other = self.items("mixes/rock")[0]["ref"], self.items("mixes/rock", theirs)[0]["ref"]
        self.store.destroy_user(str(ME))
        assert self.ctx.player_refs.get(ME, mine) is None and self.ctx.player_refs.get(OTHER, other) is not None

        self.store.forget_all()
        assert self.ctx.player_refs.get(OTHER, other) is None and self.ctx.mixes.today().mixes == {}

    def test_o_apagamento_durante_a_espera_nao_deixa_nenhum_ref(self):
        async def erased(*args):
            self.store.destroy_user(str(ME))
            return []

        self.world.feed.similar_tracks = erased
        response = self.ask("similar")

        assert (response.code, error_code(response)) == (401, "session_expired")
        assert self.ctx.player_refs._lists == {}


class RecentPlaysTest(DiscoverCase):
    def recent(self, user_id=ME):
        session = self.mine if user_id == ME else self.new_session(user_id=str(user_id))
        response = self.api("GET", "/player/recent", session=session)
        assert response.code == 200, response.body
        body = body_of(response)
        CHECKER.check("GET", "/api/v1/player/recent", response)
        return body["items"]

    def test_o_historico_da_call_sai_do_mais_novo_sem_repetir_sem_ao_vivo_e_sem_quem_pediu(self):
        first, second, again = tune("a", ME), tune("b", OTHER), tune("a2", OTHER, url=tune("a").uri)
        self.world.player.played.extend([first, second, again])

        rows = self.recent()

        assert [row["title"] for row in rows] == ["Música a2", "Música b"]
        assert {row["requester"] for row in rows} == {None}
        assert str(OTHER) not in str(rows)

    def test_quem_nao_esta_na_call_nao_ve_nada(self):
        self.world.player.played.append(tune("a"))

        assert self.recent(3003) == []


class DiscoverRoutesTest(DiscoverCase):
    def test_o_limite_e_das_listas_juntas_e_de_cada_pessoa(self):
        codes = [self.ask(path).code for path in ("top", "chart", "similar", "mixes", "chart") * 6]

        assert set(codes) == {200}
        assert self.ask("top").code == 429
        assert self.ask("top", self.new_session(user_id=str(OTHER))).code == 200

    def test_o_banco_fora_e_503(self):
        async def broken(*args, **kwargs):
            raise OSError

        self.pool.database.query_data = self.pool.database.get_data = broken

        assert error_code(self.ask("top")) == "bot_unavailable"

    def test_as_features_dizem_o_que_esta_ligado(self):
        def switched():
            features = body_of(self.api("GET", "/meta"))["features"]
            return [name for name in (DISCOVER_FEATURE, SIMILAR_FEATURE, MIXES_FEATURE) if name in features]

        self.pool.bots = [NS(application_id=1, is_ready=lambda: False)]
        assert switched() == [DISCOVER_FEATURE, SIMILAR_FEATURE, MIXES_FEATURE]
