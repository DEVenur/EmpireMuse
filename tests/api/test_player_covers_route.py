"""``GET /player/covers/{kind}/{id}``: só a capa de uma música da call da pessoa ou de um ``ref`` dela (PT-32)."""

from unittest.mock import patch

import pytest

from empiremuse.player.requests import Request
from empiremuse.utils.music.player_covers import Cover
from tests.api.support import ApiTestCase, body_of, error_code
from tests.api.test_openapi_contract import SpecChecker, documented, load_spec
from tests.support.live_world import LiveWorld, join_pools, tune

pytestmark = pytest.mark.critical

SPEC_PATH = "/api/v1/player/covers/{kind}/{id}"
ME, OTHER = 1001, 2002
THUMB = "https://i.ytimg.com/vi/a/hqdefault.jpg"
SMALL, LARGE = (b"RIFF\x0e\0\0\0WEBP" + bytes([n]) * 10 for n in (1, 2))
SPEC = load_spec()
CHECKER = SpecChecker(SPEC)


class PlayerCoverTest(ApiTestCase):
    def make_pool(self):
        mine = LiveWorld((ME,), current=tune("minha", ME, thumb=THUMB), queue=[tune("fila", ME, thumb=THUMB)])
        theirs = LiveWorld((OTHER,), guild_id=2, current=tune("alheia", OTHER, thumb=THUMB), queue=[])
        self.mine, pool = mine, join_pools(mine, theirs)
        pool.bots, pool.database, self.asked = [], None, []
        return pool

    async def cover_body(self, url):
        self.asked.append(str(url))
        return b"\xff\xd8\xff\xe0" + bytes(20)

    async def cover_images(self, fmt, data):
        return SMALL, LARGE

    def cover(self, kind, ident, *, size="?s=96", session=None):
        self._mine = getattr(self, "_mine", None) or self.new_session()
        response = self.api("GET", f"/player/covers/{kind}/{ident}{size}", session=session or self._mine)
        CHECKER.check("GET", SPEC_PATH, response)
        return response

    def test_a_capa_da_musica_que_toca_da_fila_e_de_um_ref_da_pessoa(self):
        ref = self.ctx.player_refs.keep(ME, [tune("achada", 0, thumb=THUMB)])[0]
        answers = [self.cover("t", "minha"), self.cover("t", "fila", size="?s=480"), self.cover("r", ref)]

        assert [(answer.code, answer.body) for answer in answers] == [(200, SMALL), (200, LARGE), (200, SMALL)]
        assert answers[0].headers["Cache-Control"] == "private, max-age=86400"
        assert self.asked == [THUMB]

    def test_a_de_outra_call_a_de_outra_pessoa_e_a_que_nao_existe_sao_o_mesmo_404(self):
        ref = self.ctx.player_refs.keep(OTHER, [tune("achada", 0, thumb=THUMB)])[0]
        self.mine.player.queue.append(tune("sem-capa", ME, thumb=None))
        asks = [("t", "alheia"), ("t", "inventada"), ("r", ref), ("r", "minha"), ("p", "minha"), ("t", "sem-capa")]
        answers = [self.cover(*ask) for ask in asks]
        self.mine.leave(ME)
        answers.append(self.cover("t", "minha"))

        assert [(answer.code, error_code(answer)) for answer in answers] == [(404, "not_found")] * 7
        assert self.asked == []

    @pytest.mark.regression
    def test_a_de_um_pedido_so_sai_para_quem_o_ve(self):
        world = self.mine
        world.join(3)
        ends = world.service.now() + 60
        world.player.requests.items = tuple(
            Request(f"pedido-{uid}", uid, (tune(f"de-{uid}", uid, thumb=THUMB),), ends, 0) for uid in (ME, 3)
        )

        assert [self.cover("t", f"de-{uid}").code for uid in (ME, 3)] == [200, 404]
        world.player.named_dj.add(ME)
        assert self.cover("t", "de-3").code == 200
        world.leave(3)
        assert self.cover("t", "de-3").code == 404
        world.now += 60  # venceu, também antes de sair da lista
        assert self.cover("t", f"de-{ME}").code == 404

    def test_a_activity_ve_so_a_call_do_servidor_dela(self):
        here, there = self.new_activity_session(guild_id=1), self.new_activity_session(guild_id=2)

        assert self.cover("t", "minha", session=here).code == 200
        assert self.cover("t", "minha", session=there).code == 404

    def test_o_tamanho_e_um_dos_dois(self):
        for size in ("", "?s=95", "?s=096", "?s=96&s=480", "?s=1e2"):
            response = self.cover("t", "minha", size=size)
            assert (response.code, body_of(response)["error"]["fields"]) == (400, ["s"]), size

    def test_a_sessao_que_acaba_durante_a_busca_nao_recebe_a_capa(self):
        async def ends(url):
            self.store.destroy_user(str(ME))
            return b"\xff\xd8\xff\xe0" + bytes(20)

        self.cover_body = ends

        assert self.cover("t", "minha").code == 401

    def test_o_limite_e_so_das_capas(self):
        codes = [self.cover("t", "minha").code for _ in range(241)]

        assert codes == [200] * 240 + [429]
        assert self.api("GET", "/player", session=self._mine).code == 200

    def test_todo_status_documentado_e_observado(self):
        path, got = "/player/covers/t/minha?s=96", set()
        session = self.new_session()

        def call(status, asked=path, **kw):
            response = self.api("GET", asked, **{"session": session, **kw})
            assert response.code == status, response.body
            got.add(CHECKER.check("GET", SPEC_PATH, response))
            return response

        call(200)
        call(400, "/player/covers/t/minha")
        call(401, session=None)
        call(404, "/player/covers/t/outra?s=96")
        with patch.object(self.ctx.player_covers, "webp", return_value=Cover(pending=True)):
            assert call(409).headers["Retry-After"] == "1"
        with patch.object(self.ctx.player_covers, "webp", side_effect=RuntimeError("falha")):
            call(500)
        with patch.object(self.ctx.limits.player_covers, "allow", return_value=False):
            call(429)
        with patch("empiremuse.api.base.sessions_available", return_value=False):
            call(503)

        promised = {item for item in documented(SPEC) if item[1] == SPEC_PATH}
        assert promised == got
