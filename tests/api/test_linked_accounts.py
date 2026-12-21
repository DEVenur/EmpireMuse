"""``/account/connections...`` (contrato do player, I7): o consentimento à parte do login, preso à sessão, o token do Discord revogado na hora
e nunca guardado, só a conta que a pessoa mostra a todos, e nada de volta depois de um desligamento ou de um apagamento (PT-33, PT-34)."""

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from empiremuse.panel.oauth import ISSUER, DiscordOAuthError
from empiremuse.utils.db import LocalDatabase
from empiremuse.utils.erasure import ErasureService, ErasureTombstones
from empiremuse.utils.music.audio_sources.spotify_profile import Profile, ProfilePlaylist, Status
from empiremuse.utils.user_connections import ConnectionsUnavailable
from empiremuse.utils.user_locks import UserLocks
from tests.api.support import ACCESS_TOKEN, USER, ApiTestCase, FakeOAuth, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, documented, load_spec

pytestmark = pytest.mark.critical

BASE = "/api/v1/account/connections"
ME, OTHER = 1001, 2002
DAY = 24 * 60 * 60
CHANNEL, PROFILE = "UC" + "a" * 22, "joao.silva"
BACK = "https://painel.example.com/auth/connections/callback"
SPEC = load_spec()
CHECKER = SpecChecker(SPEC)


def account(type_, id_, **fields):
    return {"type": type_, "id": id_, "name": f"Conta {type_}", "verified": True, "visibility": 1, **fields}


BOTH = [account("youtube", CHANNEL), account("spotify", PROFILE)]


class LinkOAuth(FakeOAuth):
    """Também o consentimento das contas: a troca só vale com o verificador do desafio que foi na URL e com o endereço dela."""

    def __init__(self, settings):
        super().__init__(settings)
        self.connections, self.challenge, self.user, self.revoked = BOTH, None, USER, []

    async def exchange_code(self, code, code_verifier, *, redirect_uri=None):
        if redirect_uri is None:
            return await super().exchange_code(code, code_verifier)
        self.calls.append("exchange")
        digest = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).decode().rstrip("=")
        if self.fail_at == "exchange" or code != "volta" or (digest, redirect_uri) != (self.challenge, BACK):
            raise DiscordOAuthError("recusado", self.fail_status or 400)
        self.issued[ACCESS_TOKEN] = self.user
        return ACCESS_TOKEN

    async def fetch_connections(self, access_token):
        self.calls.append("connections")
        if self.fail_at == "connections":
            raise DiscordOAuthError("falha", 500)
        return self.connections

    async def revoke(self, access_token):
        self.revoked.append(access_token)
        await super().revoke(access_token)


class LinkedCase(ApiTestCase):
    def make_pool(self):
        pool = super().make_pool()
        folder = self.enterContext(TemporaryDirectory())
        pool.database, pool.local_database = LocalDatabase(f"{folder}/a"), LocalDatabase(f"{folder}/b")
        pool.user_locks, pool.erasure_tombstones = UserLocks(), ErasureTombstones(clock=self.clock)
        pool.lastfm_sessions, pool.user_prefix_cache = {}, {}
        return pool

    def setUp(self):
        super().setUp()
        self.oauth, self.opened, self.profiles = LinkOAuth(self.settings), [], []
        self.spotify_reader = SimpleNamespace(read=self.profile, forget=lambda profile_id: None)
        self.mine, self.theirs = self.new_session(), self.new_session(user_id=str(OTHER))
        self.oauth.calls.clear()
        self.oauth.revoked.clear()

    def channel_page(self, url):
        self.opened.append(url)
        return {"entries": [{"url": "https://www.youtube.com/playlist?list=PLabc", "title": "Do canal"}]}

    async def profile(self, profile_id, person):
        self.profiles.append((profile_id, person))
        return Profile(Status.LISTED, playlists=(ProfilePlaylist("a" * 22, "Do perfil"),))

    def ask(self, method, path="", body=None, *, session=None, raw_body=None):
        """Um pedido, com a resposta conferida contra o contrato; ``self.seen`` guarda (método, rota, status)."""
        for name in ("connections_read", "connections_write", "connections_playlists", "connections_export"):
            getattr(self.ctx.limits, name)._hits.clear()
        response = self.api(
            method, f"/account/connections{path}", session=session or self.mine, body=body, raw_body=raw_body
        )
        self.seen = CHECKER.check(
            method, BASE + path.replace("/youtube", "/{type}").replace("/spotify", "/{type}"), response
        )
        return response

    def begin(self, session=None):
        """Os parâmetros da URL do Discord; o painel mandaria o navegador para ela."""
        url = urlsplit(body_of(self.ask("POST", "/authorize", session=session))["url"])
        asked = {name: value[0] for name, value in parse_qs(url.query).items()}
        self.oauth.challenge = asked["code_challenge"]
        return asked

    def answer(self, state, *, session=None, **fields):
        return self.ask("POST", "", {"code": "volta", "state": state, "iss": ISSUER, **fields}, session=session)

    def link(self, session=None):
        response = self.answer(self.begin(session)["state"], session=session)
        assert response.code == 200, response.body
        return body_of(response)["connections"]

    def documents(self):
        return list(self.pool.database._connect["global"]["user_connections"].find())

    def linked(self, session=None):
        return [item["type"] for item in body_of(self.ask("GET", session=session))["connections"]]


class LinkTest(LinkedCase):
    def test_liga_as_duas_contas_mostra_e_exporta(self):
        asked = self.begin()
        shown = body_of(self.answer(asked["state"]))["connections"]
        listed = body_of(self.ask("GET"))["connections"]
        exported = body_of(self.ask("GET", "/export"))["connections"]

        assert (asked["scope"], asked["redirect_uri"], asked["code_challenge_method"]) == (
            "identify connections",
            BACK,
            "S256",
        )
        assert asked["prompt"] == "consent"
        assert shown == listed and [item["name"] for item in listed] == ["Conta youtube", "Conta spotify"]
        assert [{k: v for k, v in item.items() if k != "id"} for item in exported] == listed
        assert [item["id"] for item in exported] == [CHANNEL, PROFILE]
        assert self.linked(self.theirs) == []

    def test_so_fica_a_conta_verificada_nao_revogada_e_visivel_dos_dois_servicos(self):
        self.link()
        self.oauth.connections = [
            account("youtube", CHANNEL, visibility=0),
            account("spotify", PROFILE, verified=False),
            account("spotify", PROFILE, revoked=True),
            account("steam", "7656"),
        ]

        assert self.link() == [] and self.linked() == []

    def test_o_token_e_lido_uma_vez_revogado_e_nunca_guardado_nem_registrado(self):
        with self.assertLogs(level="DEBUG") as logs:
            self.link()
            self.oauth.fail_at = "connections"
            failed = self.answer(self.begin()["state"])
            self.oauth.fail_at = "revoke"
            unrevoked = self.answer(self.begin()["state"])
        saved = json.dumps(self.documents())

        once = ["exchange", "user", "connections", "revoke"]
        assert self.oauth.calls == [*once * 3, "revoke"]  # a revogação que falha é tentada de novo, uma vez
        assert self.oauth.revoked == [ACCESS_TOKEN] * 4
        assert (failed.code, unrevoked.code, self.linked()) == (502, 200, ["youtube", "spotify"])
        assert ACCESS_TOKEN not in saved
        assert not [line for line in logs.output if ACCESS_TOKEN in line or CHANNEL in line or PROFILE in line]

    def test_so_a_falha_passageira_da_revogacao_e_tentada_de_novo(self):
        for status, tries in ((None, 2), (503, 2), (400, 1)):
            answers = [DiscordOAuthError("falha", status), None]
            self.oauth.revoke = AsyncMock(side_effect=answers)
            assert self.answer(self.begin()["state"]).code == 200
            assert self.oauth.revoke.await_args_list == [((ACCESS_TOKEN,),)] * tries, status

    def test_o_que_foi_desligado_durante_a_ligacao_nao_volta(self):
        self.link()
        state, fetch = self.begin()["state"], self.oauth.fetch_connections

        async def unlinked_meanwhile(token):
            store = self.ctx.linked_accounts.store
            await store.disconnect(store.writer(OTHER, lambda: True), "spotify")  # o de outra pessoa não conta
            await store.disconnect(store.writer(ME, lambda: True), "youtube")
            return await fetch(token)

        self.oauth.fetch_connections = unlinked_meanwhile
        shown = [item["type"] for item in body_of(self.answer(state))["connections"]]
        self.oauth.fetch_connections = fetch

        assert shown == self.linked() == ["spotify"]
        assert [item["type"] for item in self.link()] == ["youtube", "spotify"]  # só valia para aquela ligação

    def test_a_sessao_que_acaba_durante_a_leitura_nao_liga_nada(self):
        state, fetch = self.begin()["state"], self.oauth.fetch_connections

        async def logged_out(token):
            self.store.destroy_api(self.mine)
            return await fetch(token)

        self.oauth.fetch_connections = logged_out

        assert self.answer(state).code == 401 and self.documents() == []

    def test_a_conta_de_outra_pessoa_do_discord_nao_e_lida(self):
        self.oauth.user = {**USER, "id": str(OTHER)}
        response = self.answer(self.begin()["state"])

        assert (response.code, error_code(response)) == (403, "reauth_user_mismatch")
        assert self.oauth.calls == ["exchange", "user", "revoke"] and self.linked() == []


class ConsentTest(LinkedCase):
    def refused(self, state, *, session=None, **fields):
        """O campo recusado, sem nenhuma chamada ao Discord."""
        response = self.answer(state, session=session, **fields)
        assert (response.code, self.oauth.calls) == (400, [])
        return body_of(response)["error"]["fields"]

    def test_a_volta_so_vale_na_sessao_que_comecou_uma_vez_e_por_10_minutos(self):
        state = self.begin()["state"]
        another = self.new_session()  # a mesma pessoa, noutro navegador
        self.oauth.calls.clear()

        assert self.refused("errado") == ["state"]  # não gasta o certo
        assert self.refused(state, session=another) == self.refused(state, session=self.theirs) == ["state"]
        old, state = state, self.begin()["state"]
        assert self.refused(old) == ["state"]  # um começo novo invalida o anterior
        assert self.answer(state).code == 200
        self.oauth.calls.clear()
        assert self.refused(state) == ["state"]
        late = self.begin()["state"]
        self.clock.advance(601)
        assert self.refused(late) == ["state"]

    def test_a_volta_de_outro_emissor_e_recusada_antes_da_troca(self):
        for iss in ("https://discord.com.example", "http://discord.com"):
            assert self.refused(self.begin()["state"], iss=iss) == ["iss"]
        response = self.ask("POST", "", {"code": "volta", "state": self.begin()["state"]})

        assert (response.code, body_of(response)["error"]["fields"], self.oauth.calls) == (400, ["iss"], [])

    def test_o_codigo_recusado_pelo_discord_nao_muda_as_contas(self):
        self.link()
        refused = self.answer(self.begin()["state"], code="outro")

        assert (refused.code, body_of(refused)["error"]["fields"]) == (400, ["code"])
        assert self.linked() == ["youtube", "spotify"]

    def test_o_token_da_activity_nao_entra_em_nenhuma_rota(self):
        activity = self.new_activity_session()
        for method, path in (("GET", ""), ("POST", "/authorize"), ("GET", "/export"), ("GET", "/youtube/playlists")):
            assert self.ask(method, path, session=activity).code == 401
        assert self.ask("DELETE", "/youtube", session=activity).code == 401


class ListingTest(LinkedCase):
    def test_as_playlists_das_duas_contas_e_o_uso_do_dia(self):
        self.link()
        self.advance_days(3)
        youtube, spotify = (
            body_of(self.ask("GET", "/youtube/playlists")),
            body_of(self.ask("GET", "/spotify/playlists")),
        )
        dates = {(item["linked_at"][:10], item["last_used_day"]) for item in body_of(self.ask("GET"))["connections"]}
        start, today = (datetime.fromtimestamp(self.wall.now - days * DAY, UTC).date().isoformat() for days in (3, 0))

        assert youtube == {
            "status": "listed",
            "playlists": [{"name": "Do canal", "url": "https://www.youtube.com/playlist?list=PLabc"}],
        }
        assert spotify["playlists"] == [{"name": "Do perfil", "url": f"https://open.spotify.com/playlist/{'a' * 22}"}]
        assert self.opened == [f"https://www.youtube.com/channel/{CHANNEL}/playlists"]
        assert self.profiles == [(PROFILE, ME)] and dates == {(start, today)}
        assert self.ask("GET", "/youtube/playlists", session=self.theirs).code == 404

    def advance_days(self, days):
        self.wall.advance(days * DAY)
        self.mine, self.theirs = self.new_session(), self.new_session(user_id=str(OTHER))

    def test_ligar_de_novo_descarta_a_lista_da_conta_de_antes(self):
        self.link()
        self.ask("GET", "/youtube/playlists")
        other = "UC" + "b" * 22
        self.oauth.connections = [account("youtube", other)]
        self.link()
        self.ask("GET", "/youtube/playlists")

        assert [url.split("/")[4] for url in self.opened] == [CHANNEL, other]

    def logout_after(self, method):
        """A sessão acaba com a gravação já feita, antes de a resposta do banco chegar à rota."""
        write = getattr(self.pool.database, method)

        async def written(*args, **kwargs):
            saved = await write(*args, **kwargs)
            self.store.destroy_api(self.mine)
            return saved

        return patch.object(self.pool.database, method, written)

    @pytest.mark.regression
    def test_ligar_outra_conta_com_a_sessao_acabando_na_gravacao_descarta_a_lista_de_antes(self):
        self.link()
        self.ask("GET", "/youtube/playlists")
        other = "UC" + "b" * 22
        self.oauth.connections = [account("youtube", other)]
        state = self.begin()["state"]
        with self.logout_after("save_doc_cas"):
            assert self.answer(state).code == 401
        self.mine = self.new_session()
        self.ask("GET", "/youtube/playlists")

        assert [url.split("/")[4] for url in self.opened] == [CHANNEL, other]

    @pytest.mark.regression
    def test_desligar_com_a_sessao_acabando_na_gravacao_descarta_a_lista(self):
        self.oauth.connections = BOTH[:1]
        self.link()
        self.ask("GET", "/youtube/playlists")
        with self.logout_after("delete_doc_cas"):
            assert self.ask("DELETE", "/youtube").code == 401

        assert (self.documents(), dict(self.ctx.linked_accounts.lists._read)) == ([], {})

    def test_a_sessao_que_acaba_durante_a_leitura_do_banco_nao_ve_as_contas(self):
        self.link()
        for path in ("", "/export"):
            with self.logout_after("find_doc"):
                assert self.ask("GET", path).code == 401
            self.mine = self.new_session()

    def test_o_hardreset_esquece_as_listas_os_perfis_e_os_consentimentos(self):
        forgotten = []
        self.spotify_reader.forget = forgotten.append
        self.link()
        self.ask("GET", "/youtube/playlists")
        self.ask("GET", "/spotify/playlists")
        self.begin()
        linked = self.ctx.linked_accounts
        caches = (linked.lists._read, linked.lists._profiles, linked.consents._open)
        assert [len(cache) for cache in caches] == [1, 1, 1]

        forgotten.clear()
        self.store.forget_all()

        assert [len(cache) for cache in caches] == [0, 0, 0] and forgotten == [PROFILE]

    def test_as_respostas_sem_lista_nao_sao_erros(self):
        self.link()
        for status in (Status.EMPTY, Status.UNAVAILABLE):
            self.spotify_reader.read = AsyncMock(return_value=Profile(status))
            answer = self.ask("GET", "/spotify/playlists")
            assert (answer.code, body_of(answer)) == (200, {"status": status, "playlists": []})

    def test_a_conta_sem_uso_ha_180_dias_nao_aparece(self):
        self.link()
        self.advance_days(180)

        assert self.linked() == [] and self.ask("GET", "/youtube/playlists").code == 404

    def during_the_read(self, act):
        """A resposta de uma leitura do Spotify, com ``act`` feito por outro pedido no meio dela."""
        others = []

        async def read(profile_id, person):
            others.append(asyncio.ensure_future(act()))
            await asyncio.wait(others)
            return await self.profile(profile_id, person)

        self.spotify_reader.read = read
        response = self.ask("GET", "/spotify/playlists")
        self.io_loop.run_sync(lambda: others[0])
        return response

    def test_desligar_para_a_leitura_e_tira_so_essa_conta(self):
        self.link()
        self.ask("GET", "/youtube/playlists")

        async def unlink():
            url = self.get_url(f"{BASE}/spotify")
            headers = {"Authorization": f"Bearer {self.settings.service_key}", "X-EM-Session": self.mine}
            await self.http_client.fetch(url, method="DELETE", headers=headers)

        response = self.during_the_read(unlink)

        assert (response.code, self.profiles, self.linked()) == (404, [], ["youtube"])
        assert self.ask("DELETE", "/spotify").code == 204  # a que não está ligada dá o mesmo

    def test_o_apagamento_durante_a_leitura_e_a_ligacao_nao_deixa_nada(self):
        self.link()
        self.pool.panel_sessions = self.store
        service = ErasureService(self.pool, clock=self.clock, wall_clock=self.wall, rpc_closer=lambda user_id: False)
        self.addCleanup(lambda: [task.cancel() for task in service._tasks])

        self.begin()
        read = self.during_the_read(lambda: service.erase_user(ME, source="slash"))
        assert not self.ctx.linked_accounts.consents._open
        self.mine = self.new_session()
        state = self.begin()["state"]
        fetch, erasures = self.oauth.fetch_connections, []

        async def erased_meanwhile(token):
            erasures.append(asyncio.ensure_future(service.erase_user(ME, source="slash")))
            await asyncio.wait(erasures)
            return await fetch(token)

        self.clock.advance(1)
        self.oauth.fetch_connections = erased_meanwhile
        linking = self.answer(state)

        assert (read.code, linking.code, self.profiles) == (401, 401, [])
        assert self.documents() == []
        linked = self.ctx.linked_accounts
        assert not linked.lists._profiles and not linked.lists._jobs


class RoutesTest(LinkedCase):
    def test_todo_status_documentado_e_observado(self):
        self.got = set()
        self.link()
        store, consents = self.ctx.linked_accounts.store, self.ctx.linked_accounts.consents
        body = {"code": "volta", "state": "x", "iss": ISSUER}
        for method, path, sent, bucket, name in (
            ("GET", "", None, "read", "all"),
            ("GET", "/export", None, "export", "all"),
            ("GET", "/spotify/playlists", None, "playlists", "use"),
            ("DELETE", "/spotify", None, "write", "disconnect"),
            ("POST", "/authorize", None, "write", None),
            ("POST", "", body, "write", None),
        ):
            self.call(401, method, path, sent, session="nenhuma")
            spent = SimpleNamespace(allow=lambda user_id: False, retry_after=lambda user_id: 1, _hits={})
            with patch.object(self.ctx.limits, f"connections_{bucket}", spent):
                self.call(429, method, path, sent)
            if name is None:
                with patch.object(self, "oauth", None):
                    self.call(503, method, path, sent)
                with patch.object(consents, "start" if path else "finish", side_effect=RuntimeError):
                    self.call(500, method, path, sent)
                continue
            for error, status in ((ConnectionsUnavailable(), 503), (RuntimeError("falha"), 500)):
                with patch.object(store, name, side_effect=error):
                    self.call(status, method, path, sent)
        self.call(200, "GET", "")
        self.call(200, "GET", "/export")
        self.call(200, "GET", "/spotify/playlists")
        self.call(204, "DELETE", "/spotify")
        self.call(404, "GET", "/spotify/playlists")
        self.call(200, "POST", "/authorize")
        self.call(400, "POST", "", body)
        self.call(415, "POST", "", raw_body="x")
        self.call(200, "POST", "", {**body, "state": self.begin()["state"]})
        self.oauth.fail_at = "connections"
        self.call(502, "POST", "", {**body, "state": self.begin()["state"]})
        self.oauth.fail_at, self.oauth.user = None, {**USER, "id": str(OTHER)}
        self.call(403, "POST", "", {**body, "state": self.begin()["state"]})

        assert {item for item in documented(SPEC) if item[1].startswith(BASE)} == self.got

    def call(self, status, method, path, body=None, **kw):
        response = self.ask(method, path, body, **kw)
        assert response.code == status, (method, path, response.body)
        self.got.add(self.seen)

    def test_seis_por_minuto_em_cada_balde_e_por_pessoa(self):
        def codes(method, path, session):
            return [self.api(method, f"/account/connections{path}", session=session).code for _ in range(7)]

        assert codes("POST", "/authorize", self.mine) == [200] * 6 + [429]
        assert self.api("DELETE", "/account/connections/youtube", session=self.mine).code == 429  # o mesmo balde
        assert codes("GET", "", self.mine) == codes("GET", "/export", self.mine) == [200] * 6 + [429]
        assert codes("GET", "/youtube/playlists", self.mine) == [404] * 6 + [429]
        assert codes("GET", "", self.theirs) == [200] * 6 + [429]


class LinkedOffTest(LinkedCase):
    def make_linked_accounts(self):
        return None

    def test_desligadas_as_rotas_e_o_recurso_nao_existem(self):
        for method, path in (("GET", ""), ("POST", "/authorize"), ("GET", "/export"), ("DELETE", "/youtube")):
            assert self.api(method, f"/account/connections{path}", session=self.mine).code == 404
        self.pool.bots = [SimpleNamespace(application_id="123456789012345678", is_ready=lambda: True)]
        assert "linked-accounts" not in body_of(self.api("GET", "/meta"))["features"]
