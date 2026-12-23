"""``/playlists...`` (contrato do player, I6): só o dono, ``rev`` só inteiro, o link guardado conferido de novo ao tocar, o apagamento durante
uma importação e a exportação inteira (PT-29, PT-31, PT-33)."""

import asyncio
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from empiremuse.player.results import Refused
from empiremuse.rules.user_playlists import Limits
from empiremuse.utils.db import LocalDatabase
from empiremuse.utils.erasure import ErasureService, ErasureTombstones
from empiremuse.utils.url_guard import UnsafeUrl
from empiremuse.utils.user_locks import UserLocks
from empiremuse.utils.user_playlists import PlaylistsUnavailable, UserPlaylists
from tests.api.support import ApiTestCase, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, documented, load_spec
from tests.support.audio_node import AudioNode, Listing
from tests.support.live_world import LiveWorld, tune

pytestmark = pytest.mark.critical

BASE = "/api/v1/playlists"
ME, OTHER = 1001, 2002
THUMB = "https://i.ytimg.com/vi/a/hqdefault.jpg"
LIST = "https://www.youtube.com/playlist?list=PLabc"
SPEC = load_spec()
CHECKER = SpecChecker(SPEC)


def video(n):
    return f"https://www.youtube.com/watch?v=video{n:06d}"


def tunes(*numbers):
    return [tune(f"m{n}", 0, url=video(n), thumb=THUMB) for n in numbers]


class PlaylistCase(ApiTestCase):
    limits = Limits(3, 5)

    def make_pool(self):
        self.world = LiveWorld((ME, OTHER), queue=[tune("antes", OTHER)], dj_role={ME})
        self.node = AudioNode(
            "ytsearch", sources=("youtube",), answers={LIST: Listing("Minha lista", tunes(*range(7)))}
        )
        self.world.bot.music.nodes = {"n": self.node}
        pool = self.world.pool
        pool.bots, pool.spotify, pool.deezer = [], None, None
        folder = self.enterContext(TemporaryDirectory())
        pool.database, pool.local_database = LocalDatabase(f"{folder}/a"), LocalDatabase(f"{folder}/b")
        pool.user_locks, pool.erasure_tombstones = UserLocks(), ErasureTombstones(clock=self.clock)
        return pool

    def make_playlists(self):
        return UserPlaylists(self.pool, self.limits, wall_clock=self.wall)

    def setUp(self):
        super().setUp()
        self.checked, self.while_checking = [], None
        self.mine, self.theirs = self.new_session(), self.new_session(user_id=str(OTHER))

    async def guard_url(self, url, **_):
        self.checked.append(url)
        if self.while_checking is not None:
            self.while_checking()
        if "proibida" in url:
            raise UnsafeUrl("proibida.bandcamp.com")

    def ask(self, method, path="", body=None, *, session=None, key=None, raw_body=None):
        """Um pedido, com a resposta conferida contra o contrato; ``self.seen`` guarda (método, rota, status)."""
        headers = {"Idempotency-Key": key} if key else {}
        response = self.api(
            method, f"/playlists{path}", session=session or self.mine, body=body, headers=headers, raw_body=raw_body
        )
        path = path.partition("?")[0]
        head, _, tail = path.lstrip("/").partition("/")
        fixed = head in ("", "import", "export") or (head == "favorites" and (method == "PUT" or tail == "check"))
        template = path if fixed else "/{playlist_id}" + (f"/{tail}" if tail else "")
        self.seen = CHECKER.check(method, BASE + template, response)
        return response

    def new(self, name="Festa", songs=(), session=None):
        """O id de uma playlist com as músicas ``songs``, criada pela API; com músicas, a versão é a 2."""
        playlist = body_of(self.ask("POST", "", {"name": name}, session=session))["id"]
        if songs:
            refs = self.ctx.player_refs.keep(OTHER if session == self.theirs else ME, tunes(*songs))
            added = self.change(playlist, 1, *({"op": "add", "ref": ref} for ref in refs), session=session)
            assert added.code == 200, added.body
        return playlist

    def change(self, playlist, rev, *ops, session=None):
        return self.ask("PATCH", f"/{playlist}", {"rev": rev, "ops": list(ops)}, session=session)

    def play(self, playlist, *, key="chave-de-teste-1", session=None, **body):
        return self.ask("POST", f"/{playlist}/play", body, key=key, session=session)

    def items(self, playlist, session=None):
        return body_of(self.ask("GET", f"/{playlist}", session=session))["items"]

    def tamper(self, playlist, index, **fields):
        """O documento mexido direto no banco."""
        table = self.pool.database._connect["global"]["user_playlists"]
        items = [dict(item) for item in table.find_one({"_id": playlist})["items"]]
        items[index].update(fields)  # em ``favorites``, o ``_id`` do banco
        table.update_one({"_id": playlist}, {"$set": {"items": items}})

    def others(self):
        """As da lista, sem as favoritas, que vêm sempre primeiro."""
        favorites, *others = body_of(self.ask("GET"))["playlists"]
        assert (favorites["id"], favorites["favorites"]) == ("favorites", True)
        return others

    def queue(self):
        return [track.uri for track in self.world.player.queue]


class PlaylistStoreTest(PlaylistCase):
    def test_criar_mudar_copiar_listar_e_apagar(self):
        playlist = self.new("  Festa\n de sexta ", (1, 2, 3))
        items = self.items(playlist)
        ids = [item["item_id"] for item in items]
        changed = body_of(
            self.change(
                playlist,
                2,
                {"op": "move", "item_id": ids[2], "before_id": ids[0]},
                {"op": "remove", "item_id": ids[1]},
                {"op": "rename", "name": "Sexta"},
            )
        )
        copy = body_of(self.ask("POST", f"/{playlist}/copy"))
        listed = body_of(self.ask("GET"))

        assert items[0] == {
            "item_id": ids[0],
            "source": "youtube",
            "title": "Música m1",
            "author": "Artista",
            "duration_ms": 200_000,
            "url": video(1),
            "has_cover": True,
        }
        assert (changed["name"], changed["rev"]) == ("Sexta", 3)
        assert [item["item_id"] for item in changed["items"]] == [ids[2], ids[0]]
        assert copy["name"] == "Sexta (2)"
        assert listed["limits"] == {"playlists": 3, "items": 5}
        assert sorted((p["name"], p["count"], p["duration_ms"], p["cover_items"]) for p in listed["playlists"][1:]) == [
            ("Sexta", 2, 400_000, [ids[2]]),  # as duas têm a mesma capa
            ("Sexta (2)", 2, 400_000, [ids[2]]),
        ]
        assert self.ask("DELETE", f"/{playlist}", {"rev": 3}).code == 204
        assert self.ask("GET", f"/{playlist}").code == 404
        assert [item["title"] for item in self.items(copy["id"])] == ["Música m3", "Música m1"]

    def test_a_de_outra_pessoa_e_a_que_nao_existe_sao_o_mesmo_404_em_cada_rota(self):
        hers = self.new("Dela", (1,), session=self.theirs)
        item = self.items(hers, session=self.theirs)[0]["item_id"]
        for playlist in (hers, "0" * 16):
            answers = [
                self.ask("GET", f"/{playlist}"),
                self.change(playlist, 2, {"op": "remove", "item_id": item}),
                self.change(playlist, 999, {"op": "rename", "name": "Tomada"}),
                self.ask("DELETE", f"/{playlist}", {"rev": 2}),
                self.ask("DELETE", f"/{playlist}", {"rev": 999}),
                self.ask("POST", f"/{playlist}/copy"),
                self.play(playlist, key=f"chave-{playlist}"),
                self.api("GET", f"/player/covers/p/{playlist}.{item}?s=96", session=self.mine),
            ]
            assert [(a.code, set(body_of(a)["error"])) for a in answers] == [(404, {"code", "request_id"})] * 8
        assert self.others() == body_of(self.ask("GET", "/export"))["playlists"] == []
        assert body_of(self.ask("GET", f"/{hers}", session=self.theirs))["rev"] == 2
        assert self.queue() == ["https://example.com/antes"]

    def test_a_versao_e_so_um_inteiro_e_o_corpo_ruim_diz_o_campo(self):
        playlist, rename = self.new(songs=(1,)), {"op": "rename", "name": "Outra"}
        self.ctx.limits.playlists_write.allow = lambda user_id: True
        for rev in ({"$gt": 0}, {"$ne": None}, [2], "2", 2.0, True, None, 0):
            for method, extra in (("PATCH", {"ops": [rename]}), ("DELETE", {})):
                response = self.ask(method, f"/{playlist}", {"rev": rev, **extra})
                assert (response.code, body_of(response)["error"]["fields"]) == (400, ["rev"]), (method, rev)
        for ops, field in (
            ([], "ops"),
            ([rename] * 51, "ops"),
            ([{"op": "drop"}], "op"),
            (["rename"], "op"),
            ([{**rename, "owner": "2"}], "owner"),
            ([{"op": "rename", "name": "a"}], "name"),
            ([{"op": "remove", "item_id": {"$ne": 1}}], "item_id"),
            ([{"op": "remove", "item_id": "f" * 16}], "item_id"),
            ([{"op": "move", "item_id": "f" * 16}], "before_id"),
            ([rename, {"op": "add", "ref": "inventado"}], "ref"),
        ):
            response = self.change(playlist, 2, *ops)
            assert (response.code, body_of(response)["error"]["fields"]) == (400, [field]), ops
        for body in ({}, {"name": "\u200b\u3164a"}, {"name": ["Festa"]}, {"name": "Festa", "owner": str(OTHER)}):
            assert self.ask("POST", "", body).code == 400
        assert body_of(self.ask("GET", f"/{playlist}"))["rev"] == 2

    def test_a_versao_velha_e_409_com_a_de_agora_e_nada_muda(self):
        playlist = self.new(songs=(1,))
        old = [
            self.change(playlist, 1, {"op": "rename", "name": "Outra"}),
            self.ask("DELETE", f"/{playlist}", {"rev": 1}),
        ]

        assert [(a.code, body_of(a)["error"]["current_version"]) for a in old] == [(409, "2")] * 2
        assert body_of(self.ask("GET", f"/{playlist}"))["name"] == "Festa"

    def test_o_ref_de_outra_pessoa_nao_entra_e_o_link_de_fora_e_recusado(self):
        playlist = self.new()
        hers = self.ctx.player_refs.keep(OTHER, tunes(1))[0]
        outside = [tune("r", 0, url="https://example.com/a.mp3"), tune("l", 0, url=LIST)]

        response = self.change(playlist, 1, {"op": "add", "ref": hers})
        assert (response.code, body_of(response)["error"]["fields"]) == (400, ["ref"])
        for ref in self.ctx.player_refs.keep(ME, outside):
            assert error_code(self.change(playlist, 1, {"op": "add", "ref": ref})) == "url_refused"
        assert self.items(playlist) == []

    def test_os_limites_de_playlists_e_de_musicas(self):
        playlist = self.new(songs=(1, 2, 3, 4))
        refs = self.ctx.player_refs.keep(ME, tunes(5, 6))
        full = self.change(playlist, 2, *({"op": "add", "ref": ref} for ref in refs))
        self.new()
        self.new()
        answers = [
            full,
            self.ask("POST", "", {"name": "Quarta"}),
            self.ask("POST", f"/{playlist}/copy"),
            self.ask("POST", "/import", {"url": LIST}),
        ]

        assert [(a.code, body_of(a)["error"]["fields"]) for a in answers] == [(400, ["limit"])] * 4
        assert len(self.items(playlist)) == 4
        assert self.node.asked == []  # sem vaga, a lista nem é buscada

    def test_description_is_private_editable_and_exported(self):
        fields = {"name": "Festa", "description": "<b>\u202e"}
        created = body_of(self.ask("POST", "", fields))
        key = created["id"]
        assert created["description"] == "<b>"
        op = {"op": "rename", **fields, "description": "Nova"}
        assert self.change(key, 1, op, session=self.theirs).code == 404
        assert body_of(self.change(key, 1, op))["description"] == "Nova"
        assert body_of(self.change(key, 2, {"op": "rename", "name": "Outra"}))["description"] == "Nova"
        assert body_of(self.ask("GET", "/export"))["playlists"][0]["description"] == "Nova"
        assert self.change(key, 3, {**op, "description": ""}).code == 200
        assert not body_of(self.ask("GET", f"/{key}")).get("description")
        for bad in (None, "x" * 161, {}):
            assert self.ask("POST", "", {**fields, "description": bad}).code == 400
            assert self.change(key, 4, {**op, "description": bad}).code == 400

    def test_a_exportacao_traz_tudo_e_so_para_o_painel(self):
        first, second = self.new("Uma", (1, 2)), self.new("Outra", (3,))
        self.new("Dela", (4,), session=self.theirs)

        exported = {p["id"]: p for p in body_of(self.ask("GET", "/export"))["playlists"]}

        assert exported.keys() == {first, second}
        assert [item["url"] for item in exported[first]["items"]] == [video(1), video(2)]
        assert exported[second]["items"][0]["cover_url"] == THUMB
        activity = self.new_activity_session()
        assert (self.ask("GET", "/export", session=activity).code, self.ask("GET", session=activity).code) == (401, 200)

    @pytest.mark.regression
    def test_uma_data_enorme_no_banco_nao_derruba_as_respostas(self):
        playlist = self.new(songs=(1,))
        table = self.pool.database._connect["global"]["user_playlists"]
        table.update_one({"_id": playlist}, {"$set": {"created_at": 10**18, "updated_at": 10**400}})

        answers = [self.ask("GET", path) for path in ("", f"/{playlist}", "/export")]

        assert [answer.code for answer in answers] == [200] * 3
        assert body_of(answers[1])["updated_at"] == "1970-01-01T00:00:00Z"

    def test_a_capa_de_uma_musica_guardada_e_so_da_dona(self):
        playlist, webp = self.new(songs=(1,)), b"RIFF\x0e\0\0\0WEBP" + bytes(10)
        path = f"/player/covers/p/{playlist}.{self.items(playlist)[0]['item_id']}?s=96"
        asked = []

        async def body(url):
            asked.append(str(url))
            return b"\xff\xd8\xff\xe0" + bytes(20)

        async def images(fmt, data):
            return webp, webp

        self.cover_body, self.cover_images = body, images
        assert self.api("GET", path, session=self.mine).body == webp
        assert self.api("GET", path, session=self.theirs).code == 404
        self.tamper(playlist, 0, cover_url="https://169.254.169.254/latest")
        assert self.api("GET", path, session=self.mine).code == 404
        with patch.object(self.ctx.playlists, "get", side_effect=PlaylistsUnavailable):
            assert self.api("GET", path, session=self.mine).code == 503
        assert asked == [THUMB]


class PlaylistPlayTest(PlaylistCase):
    def test_no_fim_da_fila_pedida_por_quem_a_tocou(self):
        playlist = self.new(songs=(1, 2))

        answer = body_of(self.play(playlist))
        again = body_of(self.play(playlist))  # a mesma chave: a mesma resposta, sem pôr de novo

        assert (answer["added"], answer["skipped"], answer["placed"], again) == (2, 0, "queue", answer)
        assert self.queue() == ["https://example.com/antes", video(1), video(2)]
        assert {track.requester for track in list(self.world.player.queue)[1:]} == {ME}

    def test_no_lugar_da_fila_so_o_dj_de_verdade_e_com_desfazer(self):
        mine, hers = self.new(songs=(1,)), self.new("Dela", (2,), session=self.theirs)
        version = self.world.player.queue.version

        denied = self.play(hers, session=self.theirs, replace=True, expected_queue=version)
        blind = self.play(mine, replace=True)
        assert (denied.code, body_of(denied)["error"]["details"]) == (403, {"reason": "not_dj"})
        assert (blind.code, body_of(blind)["error"]["fields"]) == (400, ["expected_queue"])
        assert self.queue() == ["https://example.com/antes"]

        done = self.play(mine, key="chave-de-teste-2", replace=True, expected_queue=version)
        assert (done.code, "undo" in body_of(done)) == (200, True)
        assert (self.queue(), self.world.player.current.unique_id) == ([video(1)], "atual")

    @pytest.mark.regression
    def test_o_pedido_que_parou_depois_de_mudar_a_fila_nao_e_feito_de_novo(self):
        playlist, body = self.new(songs=(1, 2)), {"replace": True, "expected_queue": self.world.player.queue.version}
        with patch("empiremuse.player.enqueue.remember_undo", side_effect=RuntimeError("falha")):
            first = self.play(playlist, **body)
        version = self.world.player.queue.version

        again = self.play(playlist, **body)

        assert (first.code, again.code, error_code(again)) == (500, 409, "conflict")
        assert body_of(again)["error"]["details"] == {"reason": "unknown"}
        assert (self.queue(), self.world.player.queue.version) == ([video(1), video(2)], version)

    @pytest.mark.regression
    def test_na_activity_a_chave_vale_so_para_o_servidor_da_sessao(self):
        playlist = self.new(songs=(1,))
        here, there = self.new_activity_session(guild_id=1), self.new_activity_session(guild_id=2)

        first, again, other = (self.play(playlist, session=session) for session in (here, here, there))

        assert (first.code, again.headers["Idempotent-Replayed"]) == (200, "true")
        assert (other.code, error_code(other)) == (409, "conflict")

    def test_o_link_trocado_no_banco_nao_toca(self):
        playlist, bad = self.new(songs=(1, 2, 3)), ("http://127.0.0.1:2333/v4/info", "https://10.0.0.1/a.mp3")
        for turn, url in enumerate((*bad, "ytsearch:algo", LIST, {"$ne": 1}, "")):
            self.tamper(playlist, 0, url=url, source="http")
            self.world.player.queue.clear()
            self.world.now += 60  # o intervalo de pedir música
            answer = body_of(self.play(playlist, key=f"chave-de-teste-{turn}"))
            assert (answer["added"], answer["skipped"]) == (2, 1), url
            assert self.queue() == [video(2), video(3)], url
        assert self.items(playlist)[0]["url"] is None

        self.world.player.queue.clear()
        for index in (1, 2):  # um site aceito cujo endereço o filtro de IP recusa
            self.tamper(playlist, index, url=f"https://proibida.bandcamp.com/track/{index}")
        response = self.play(playlist, key="chave-todas-ruins")
        assert (response.code, error_code(response), self.queue()) == (422, "url_refused", [])

    def test_a_vez_que_nao_chega_e_busy_e_nao_recusa_os_links(self):
        playlist, turn = self.new(songs=(1,)), AsyncMock(return_value=Refused("busy", {"reason": "timeout"}))
        with patch.object(self.ctx.player_search, "unsafe_links", turn):
            response = self.play(playlist)

        assert (response.code, error_code(response)) == (409, "busy")
        assert (response.headers["Retry-After"], self.queue()) == ("1", ["https://example.com/antes"])

    @pytest.mark.regression
    def test_a_call_e_as_regras_do_pedido_vem_antes_da_conferencia_dos_links(self):
        playlist, turns = self.new(songs=(1, 2)), iter(range(9))

        def refused(**body):
            response = self.play(playlist, key=f"chave-da-ordem-{next(turns)}", **body)
            return error_code(response), self.checked

        assert refused(replace=True, expected_queue="de-antes") == ("queue_changed", [])
        self.world.player.radio_mode = SimpleNamespace()
        assert refused() == ("radio_confirm_required", [])
        self.world.player.radio_mode = None
        self.world.bot.config["QUEUE_MAX_ENTRIES"] = 1
        assert refused() == ("queue_full", [])
        self.world.leave(ME)
        assert refused() == ("not_in_voice", [])

    def test_a_sessao_que_acaba_durante_a_conferencia_nao_poe_nada_na_fila(self):
        playlist = self.new(songs=(1,))
        self.while_checking = lambda: self.store.destroy_api(self.mine)

        assert error_code(self.play(playlist)) == "session_expired"
        assert (len(self.checked), self.queue()) == (1, ["https://example.com/antes"])

    def test_a_fonte_e_os_dados_do_no_guardados_nao_sao_usados(self):
        playlist = self.new(songs=(1,))
        self.tamper(playlist, 0, source="http", encoded="QAAA", identifier="http://127.0.0.1/")

        self.play(playlist)

        track = self.world.player.queue[-1]
        assert (track.info["sourceName"], track.info["identifier"], track.id) == ("youtube", "video000001", None)

    def test_segue_o_teto_da_fila_o_intervalo_e_o_modo_restrito_da_porta_unica(self):
        mine, hers = self.new(songs=(1, 2, 3)), self.new("Dela", (4,), session=self.theirs)
        self.world.bot.config["QUEUE_MAX_ENTRIES"], turns = 3, iter(range(9))

        def play(playlist=mine, **kw):
            return self.play(playlist, key=f"chave-da-porta-{next(turns)}", **kw)

        added = body_of(play())  # uma já esperava: cabem duas
        assert (added["added"], added["skipped"], len(self.queue())) == (2, 1, 3)
        full = play()
        assert (full.code, body_of(full)["error"]["details"]) == (409, {"limit": 3})
        replaced = body_of(play(replace=True, expected_queue=self.world.player.queue.version))
        assert (replaced["added"], replaced["skipped"], self.queue()) == (3, 0, [video(1), video(2), video(3)])

        self.world.player.queue.clear()
        self.world.player.restrict_mode = True
        assert body_of(play(hers, session=self.theirs))["added"] == 1  # o modo restrito não barra quem pede música
        self.world.player.restrict_mode = False
        self.world.player.queue.clear()
        self.world.bot.config["QUEUE_MAX_ENTRIES"] = 0
        self.world.now += 60
        answers = [play(hers, session=self.theirs) for _ in range(4)]
        assert [answer.code for answer in answers] == [200, 200, 200, 429]
        assert error_code(answers[3]) == "cooldown" and len(self.queue()) == 3

    def test_com_a_radio_no_ar_pede_a_confirmacao(self):
        playlist = self.new(songs=(1,))
        self.world.player.radio_mode = SimpleNamespace()

        response = self.play(playlist)

        assert (response.code, error_code(response)) == (409, "radio_confirm_required")
        assert self.queue() == ["https://example.com/antes"]

    def test_com_a_aprovacao_ligada_o_pedido_espera_o_dj_mesmo_com_a_radio_no_ar_e_a_fila_cheia(self):
        playlist, world = self.new(songs=(1, 2), session=self.theirs), self.world
        world.bot.get_data.return_value = {**world.bot.get_data.return_value, "queue_approval": True}
        world.player.radio_mode, world.bot.config["QUEUE_MAX_ENTRIES"] = SimpleNamespace(), 2
        world.player.queue.append(tune("outra", OTHER))

        waiting = body_of(self.play(playlist, session=self.theirs))

        assert (waiting["placed"], waiting["added"], waiting["skipped"]) == ("request", 0, 0)
        assert [request.user_id for request in world.player.requests.items] == [OTHER]
        assert (len(self.queue()), len(self.checked)) == (2, 1)  # o site das duas também é conferido antes do pedido

    def test_sem_a_chave_e_a_playlist_vazia(self):
        playlist = self.new()

        assert body_of(self.play(playlist, key=None))["error"]["fields"] == ["idempotency_key"]
        assert error_code(self.play(playlist)) == "no_results"


class PlaylistImportTest(PlaylistCase):
    def test_guarda_a_lista_ate_o_limite_e_diz_quantas_ficaram_de_fora(self):
        self.node.answers[LIST].tracks[1] = tune("fora", 0, url="https://example.com/a.mp3")

        for url in (LIST, f"{video(1)}&list=PLabc"):  # no vídeo aberto dentro da playlist, a playlist
            answer = self.ask("POST", "/import", {"url": url})
            assert (answer.code, body_of(answer)["added"], body_of(answer)["skipped"]) == (201, 5, 2)
        playlist = body_of(answer)["playlist"]

        assert (playlist["name"], playlist["count"]) == ("Minha lista", 5)
        assert [item["title"] for item in self.items(playlist["id"])] == [f"Música m{n}" for n in (0, 2, 3, 4, 5)]
        assert self.ctx.player_refs._users == {}

    def test_uma_musica_so_e_um_site_de_fora_sao_recusados(self):
        self.node.answers = {video(1): tunes(1)}
        one = self.ask("POST", "/import", {"url": video(1)})
        outside = self.ask("POST", "/import", {"url": "https://example.com/lista"})

        assert (one.code, body_of(one)["error"]["details"]) == (422, {"reason": "not_a_list"})
        assert (outside.code, error_code(outside)) == (422, "url_refused")
        assert self.others() == []

    def test_o_apagamento_durante_a_importacao_nao_deixa_nada(self):
        kept = self.new("Dela", session=self.theirs)
        self.new("Antiga", (1,))
        self.pool.lastfm_sessions, self.pool.user_prefix_cache = {}, {}
        self.pool.panel_sessions = self.store
        service = ErasureService(self.pool, clock=self.clock, wall_clock=self.wall, rpc_closer=lambda user_id: False)
        load, erasures = self.node.get_tracks, []

        async def erased_meanwhile(query, **kw):
            """O apagamento é outro pedido: ele cancela esta busca, e não pode ir junto."""
            erasures.append(asyncio.ensure_future(service.erase_user(ME, source="slash")))
            await asyncio.wait(erasures)
            return await load(query, **kw)

        async def finished():
            return await erasures[0]

        self.node.get_tracks = erased_meanwhile
        response = self.ask("POST", "/import", {"url": LIST})
        report = self.io_loop.run_sync(finished)
        for task in service._tasks:
            task.cancel()

        assert (response.code, error_code(response)) == (401, "session_expired")
        assert report.counts["user_playlists"] == 1
        table = self.pool.database._connect["global"]["user_playlists"]
        assert [doc["_id"] for doc in table.find()] == [kept]


@pytest.mark.regression
class PlaylistRepeatedTest(PlaylistCase):
    """Criar, copiar e importar não têm versão: a mesma chave nunca faz a segunda playlist."""

    limits = Limits(9, 5)

    def requests(self):
        source = self.new("Festa", (1,))
        return [("", {"name": "Nova"}), (f"/{source}/copy", None), ("/import", {"url": LIST})]

    def stored(self):
        return len(list(self.pool.database._connect["global"]["user_playlists"].find()))

    def test_a_que_pode_ter_sido_gravada_nao_e_feita_de_novo(self):
        save = self.pool.database.save_doc_cas

        async def answer_lost(*args, **kwargs):
            await save(*args, **kwargs)
            raise ConnectionError("a resposta do banco se perdeu")

        async def session_ended(*args, **kwargs):
            self.store.destroy_api(self.mine)
            return await save(*args, **kwargs)

        for turn, (path, body) in enumerate(self.requests()):
            for failure, status in ((answer_lost, 503), (session_ended, 401)):
                before, key = self.stored(), f"chave-{turn}-{status}"
                with patch.object(self.pool.database, "save_doc_cas", failure):
                    first = self.ask("POST", path, body, key=key)
                self.mine = self.new_session()

                again = self.ask("POST", path, body, key=key)

                assert (first.code, again.code) == (status, 409), path
                assert body_of(again)["error"]["details"] == {"reason": "unknown"}, path
                assert self.stored() == before + 1, path

    def test_a_que_falhou_antes_de_gravar_pode_ser_repetida(self):
        for turn, (path, body) in enumerate(self.requests()):
            before, key = self.stored(), f"chave-livre-{turn}"
            with patch.object(self.pool.database, "query_data", side_effect=ConnectionError("falha")):
                first = self.ask("POST", path, body, key=key)

            assert (first.code, self.ask("POST", path, body, key=key).code) == (503, 201), path
            assert self.stored() == before + 1, path


class PlaylistRoutesTest(PlaylistCase):
    limits = Limits(50, 5)

    def test_todo_status_documentado_e_observado(self):
        self.got, playlist = set(), self.new(songs=(1,))
        self.playlist = playlist
        one, item = f"/{playlist}", self.items(playlist)[0]["item_id"]
        self.ctx.idempotency.claim(str(ME), "chave-ocupada", "outro pedido")
        rename = {"rev": 2, "ops": [{"op": "rename", "name": "Festa"}]}
        for method, path, body, ok, name in (
            ("GET", "", None, 200, "summaries"),
            ("POST", "", {"name": "Nova"}, 201, "create"),
            ("POST", "/import", {"url": LIST}, 201, "check_room"),
            ("GET", "/export", None, 200, "all"),
            ("GET", one, None, 200, "get"),
            ("PATCH", one, rename, 200, "change"),
            ("POST", f"{one}/copy", None, 201, "copy"),
            ("POST", f"{one}/play", {}, 200, "get"),
            ("PUT", "/favorites", {"on": True, "from": {"playlist_id": playlist, "item_id": item}}, 200, "star"),
            ("POST", "/favorites/check", {"refs": ["nenhum"]}, 200, "favorites"),
        ):
            self.common(method, path, body, name)
            self.call(ok, method, path, body, key="chave-boa" + path[-4:].replace("/", "-"))
        self.refusals(playlist)
        self.common("DELETE", one, {"rev": 3}, "delete")
        self.call(409, "DELETE", one, {"rev": 1})
        self.call(204, "DELETE", one, {"rev": 3})

        assert {item for item in documented(SPEC) if item[1].startswith(BASE)} == self.got

    def call(self, status, method, path, body=None, **kw):
        for name in (
            "playlists_read",
            "playlists_write",
            "playlists_export",
            "favorites_check",
            "player_resolve",
            "player_queue",
        ):
            getattr(self.ctx.limits, name)._hits.clear()
        response = self.ask(method, path, body, **kw)
        assert response.code == status, (method, path, response.body)
        self.got.add(self.seen)

    def common(self, method, path, body, name):
        """Os status que toda rota tem: sessão, limite, banco fora, falha inesperada, corpo, dono e a chave ocupada."""
        key = {"key": "chave-dos-status"} if path.endswith("/play") else {}
        bucket = "playlists_read" if method == "GET" else "playlists_write"
        bucket = {"/export": "playlists_export", "/favorites/check": "favorites_check"}.get(path, bucket)
        spent = SimpleNamespace(allow=lambda user_id: False, retry_after=lambda user_id: 1, _hits={})
        self.call(401, method, path, body, session="nenhuma", **key)
        with patch.object(self.ctx.limits, bucket, spent):
            self.call(429, method, path, body, **key)
        for error, status in ((PlaylistsUnavailable(), 503), (RuntimeError("falha"), 500)):
            with patch.object(self.ctx.playlists, name, side_effect=error):
                self.call(status, method, path, body, **key)
        if body is not None:
            self.call(400, method, path, {"extra": 1}, **key)
            self.call(415, method, path, raw_body="x", **key)
        if path[1:17] == self.playlist:
            self.call(404, method, f"/{'0' * 16}{path[17:]}", body, **key)
        if method == "POST" and path != "/favorites/check":
            self.call(409, method, path, body, key="chave-ocupada")

    def refusals(self, playlist):
        """O que é só de uma rota."""
        outside = self.ctx.player_refs.keep(ME, [tune("f", 0, url="https://example.com/a")])[0]
        self.call(400, "GET", "?ref=nenhum")
        self.call(422, "GET", f"?ref={outside}")
        self.call(422, "PUT", "/favorites", {"on": True, "ref": outside})
        self.call(403, "PATCH", "/favorites", {"rev": 1, "ops": [{"op": "rename", "name": "Festa"}]})
        self.call(403, "DELETE", "/favorites", {"rev": 1})
        self.call(409, "PATCH", f"/{playlist}", {"rev": 1, "ops": [{"op": "rename", "name": "Festa"}]})
        self.call(422, "PATCH", f"/{playlist}", {"rev": 3, "ops": [{"op": "add", "ref": outside}]})
        with patch.object(self.ctx.playlists, "limits", Limits(1, 5)):
            self.call(400, "POST", f"/{playlist}/copy")
        for code, status in (("forbidden", 403), ("no_results", 422)):
            with patch.object(self.ctx.player_search, "open_list", return_value=Refused(code)):
                self.call(status, "POST", "/import", {"url": LIST})
            with patch.object(self.pool.player_control, "enqueue", return_value=Refused(code)):
                self.call(status, "POST", f"/{playlist}/play", {}, key="chave-das-recusas")

    def test_60_leituras_e_30_escritas_por_minuto(self):
        reads = [self.ask("GET").code for _ in range(61)]
        writes = [self.ask("POST", "", {}).code for _ in range(31)]

        assert reads == [200] * 60 + [429]
        assert writes == [400] * 30 + [429]

    @pytest.mark.regression
    def test_a_exportacao_tem_o_proprio_limite_de_cada_pessoa(self):
        codes = [self.ask("GET", "/export").code for _ in range(6)]

        assert codes == [200] * 5 + [429]
        assert (self.ask("GET").code, self.ask("GET", "/export", session=self.theirs).code) == (200, 200)

    def test_importar_e_tocar_gastam_tambem_o_limite_do_player(self):
        playlist = self.new()
        for name, path, body in (
            ("player_resolve", "/import", {"url": "https://example.com/lista"}),
            ("player_queue", f"/{playlist}/play", {}),
        ):
            limiter = getattr(self.ctx.limits, name)
            while limiter.allow(str(ME)):
                pass
            response = self.ask("POST", path, body, key="chave-do-limite")
            assert (response.code, error_code(response)) == (429, "rate_limited"), path


class PlaylistsOffTest(PlaylistCase):
    def make_playlists(self):
        return None

    def test_desligadas_as_rotas_e_o_recurso_nao_existem(self):
        saved = f"/player/covers/p/{'a' * 16}.{'a' * 16}?s=96"
        paths = ["/playlists", "/playlists/export", f"/playlists/{'a' * 16}", "/playlists/favorites", saved]

        assert [self.api("GET", path, session=self.mine).code for path in paths] == [404] * 5
        assert self.api("PUT", "/playlists/favorites", session=self.mine, body={"on": True}).code == 404
        assert self.api("POST", "/playlists/favorites/check", session=self.mine, body={"refs": ["a"]}).code == 404
        self.pool.bots = [SimpleNamespace(application_id="123456789012345678", is_ready=lambda: True)]
        self.pool.similar_songs = SimpleNamespace(configured=False)
        assert "player-playlists" not in body_of(self.api("GET", "/meta"))["features"]
