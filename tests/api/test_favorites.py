"""As favoritas, as músicas que a tela aponta (``ref``, ``track_id``, ``from``) e o desfazer das playlists (contrato do player, I6; PT-38 a
PT-46)."""

import logging
from collections import deque
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest

from empiremuse.api.errors import ApiError
from empiremuse.api.writes_playlists import parse_play
from empiremuse.rules.user_playlists import Limits, favorites_key
from tests.api.support import body_of, error_code
from tests.api.test_playlists import LIST, ME, OTHER, THUMB, PlaylistCase, tunes, video
from tests.support.live_world import LiveWorld, join_pools, tune

pytestmark = pytest.mark.critical

ISRC = "BRABC2600001"
RANDOM = "0" * 16
MINE, HERS = favorites_key(ME), favorites_key(OTHER)


def fields(response):
    return response.code, body_of(response)["error"].get("fields")


class SongCase(PlaylistCase):
    def ref(self, n, user=ME):
        return self.ctx.player_refs.keep(user, tunes(n))[0]

    def star(self, on=True, *, session=None, **song):
        return self.ask("PUT", "/favorites", {"on": on, **song}, session=session)

    def check(self, session=None, **ids):
        return self.ask("POST", "/favorites/check", ids, session=session)

    def starred(self):
        return [item["url"] for item in self.items("favorites")]

    def put_in_call(self, *numbers, world=None):
        """As músicas na fila da call; a primeira toca. Cada uma responde pelo id ``m<n>``."""
        player = (world or self.world).player
        player.current, *queue = tunes(*numbers)
        player.queue.clear()
        player.queue.extend(queue)

    def table(self):
        return self.pool.database._connect["global"]["user_playlists"]


class PlaylistSongsTest(SongCase):
    def test_a_musica_da_call_e_a_de_outra_playlist_entram_no_lugar_pedido(self):
        source, target = self.new("De onde", (1,)), self.new("Para onde", (2, 3))
        self.tamper(source, 0, isrc=ISRC)
        self.put_in_call(4, 5)
        first, kept = self.items(target)[0]["item_id"], self.items(source)[0]["item_id"]

        changed = body_of(
            self.change(
                target,
                2,
                {"op": "add", "track_id": "m5", "before_id": first},
                {"op": "add", "from": {"playlist_id": source, "item_id": kept}, "before_id": None},
            )
        )

        assert [item["url"] for item in changed["items"]] == [video(n) for n in (5, 2, 3, 1)]
        assert (changed["removed"], changed["items"][3]["item_id"] != kept) == ([], True)
        assert "isrc" not in changed["items"][3]
        exported = {p["id"]: p["items"] for p in body_of(self.ask("GET", "/export"))["playlists"]}
        assert [item["isrc"] for item in exported[target]] == [None, None, None, ISRC]

    def test_a_musica_e_dita_de_uma_forma_so(self):
        playlist, ref = self.new(songs=(1,)), self.ref(2)
        self.ctx.limits.playlists_write.allow = lambda user_id: True
        saved = {"playlist_id": playlist, "item_id": self.items(playlist)[0]["item_id"]}
        for song, bad in (
            ({}, ["from", "ref", "track_id"]),
            ({"ref": ref, "track_id": "m1"}, ["ref", "track_id"]),
            ({"from": {**saved, "owner": "2"}}, ["from"]),
            ({"from": {**saved, "item_id": {"$ne": 1}}}, ["from"]),
            ({"track_id": {"$ne": 1}}, ["track_id"]),
            ({"ref": ref, "isrc": ISRC}, ["isrc"]),
        ):
            assert fields(self.change(playlist, 2, {"op": "add", **song})) == (400, bad), song
            assert fields(self.star(**song)) == (400, bad), song
        assert fields(self.change(playlist, 2, {"op": "add", "ref": ref, "before_id": "f" * 16})) == (
            400,
            ["before_id"],
        )
        assert fields(self.ask("GET", f"?ref={ref}&track_id=m1")) == (400, ["ref", "track_id"])
        two = f"?from={playlist}.{saved['item_id']}&ref={ref}"
        assert fields(self.ask("GET", two)) == (400, ["from", "ref"])
        assert fields(self.star(on=1, ref=ref)) == (400, ["on"])
        assert (self.items(playlist)[0]["url"], self.starred()) == (video(1), [])

    def test_as_tres_formas_de_um_from_errado_dao_a_mesma_resposta(self):
        mine, hers = self.new(songs=(1,)), self.new("Dela", (2,), session=self.theirs)
        self.star(session=self.theirs, ref=self.ref(3, OTHER))
        item = self.items(hers, session=self.theirs)[0]["item_id"]
        answers = []
        for playlist_id in (RANDOM, hers, HERS, MINE, mine, "favorites"):
            song = {"from": {"playlist_id": playlist_id, "item_id": item}}
            answers += [self.change(mine, 2, {"op": "add", **song}), self.star(**song)]
            answers.append(self.ask("GET", f"?from={playlist_id}.{item}"))
        answers += [self.ask("GET", f"?from={bad}") for bad in (mine, f"{mine}.", f"{mine}.{item}.a", "a.b", "")]

        errors = [{**body_of(answer)["error"], "request_id": ""} for answer in answers]
        assert {answer.code for answer in answers} == {400}
        assert errors == [{"code": "validation_failed", "fields": ["from"], "request_id": ""}] * len(answers)
        assert len(self.items(mine)) == 1

    def test_a_musica_que_nao_esta_na_call_da_pessoa_nao_e_achada(self):
        playlist, other = self.new(), LiveWorld((3,), guild_id=2, queue=[])
        self.star(ref=self.ref(9))
        join_pools(self.world, other)
        self.put_in_call(1)
        self.put_in_call(9, world=other)

        def answers():
            return [
                fields(self.change(playlist, 1, {"op": "add", "track_id": "m9"})),
                fields(self.star(track_id="m9")),
                fields(self.ask("GET", "?track_id=m9")),
                body_of(self.check(track_ids=["m9"]))["track_ids"],
                self.api("GET", "/player/covers/t/m9?s=96", session=self.mine).code,
            ]

        missing = [(400, ["track_id"])] * 3 + [[], 404]
        assert answers() == missing  # de outra call
        self.put_in_call(9)
        assert body_of(self.check(track_ids=["m9"]))["track_ids"] == ["m9"]
        self.world.player.radio_id = "1:100"
        assert answers() == missing  # o player da rádio 24 h
        self.world.player.radio_id = None
        self.world.gateway = False
        assert answers() == missing

    def test_a_radio_ao_vivo_e_o_site_de_fora_sao_recusados(self):
        playlist = self.new()
        self.world.player.current = tune("radio", 0, url="http://127.0.0.1:8000/live")

        answers = [
            self.change(playlist, 1, {"op": "add", "track_id": "radio"}),
            self.star(track_id="radio"),
            self.ask("GET", "?track_id=radio"),
        ]

        assert [(a.code, error_code(a)) for a in answers] == [(422, "url_refused")] * 3

    def test_a_lista_diz_em_quais_a_musica_ja_esta(self):
        first, second = self.new("Uma", (1, 2)), self.new("Outra", (3,))
        self.star(ref=self.ref(1))
        self.put_in_call(1)
        again = self.ctx.player_refs.keep(ME, [tune("x", 0, url="https://youtu.be/video000001")])[0]
        here = {
            "favorites": self.items("favorites")[0]["item_id"],
            first: self.items(first)[0]["item_id"],
            second: None,
        }

        saved = [f"from={playlist_id}.{here[playlist_id]}" for playlist_id in (first, "favorites")]
        for query in ("track_id=m1", f"ref={again}", *saved):
            listed = body_of(self.ask("GET", f"?{query}"))["playlists"]
            assert {playlist["id"]: playlist["has_item"] for playlist in listed} == here, query
        assert not any("has_item" in playlist for playlist in body_of(self.ask("GET"))["playlists"])

    def test_o_mosaico_tem_ate_quatro_capas_diferentes(self):
        playlist, thumbs = self.new(songs=(1, 2, 3, 4, 5)), ["a", "a", "b", "c", "d"]
        for index, name in enumerate(thumbs):
            self.tamper(playlist, index, cover_url=f"https://i.ytimg.com/{name}")
        ids = [item["item_id"] for item in self.items(playlist)]

        assert self.others()[0]["cover_items"] == [ids[0], ids[2], ids[3], ids[4]]
        self.tamper(playlist, 0, cover_url="http://127.0.0.1/a")
        assert self.others()[0]["cover_items"] == ids[1:]

    def test_so_as_musicas_pedidas_tocam_e_na_ordem_pedida(self):
        playlist = self.new(songs=(1, 2, 3))
        ids = [item["item_id"] for item in self.items(playlist)]

        many = [f"{n:016x}" for n in range(301)]
        assert parse_play({"items": many[:300]}).items == tuple(many[:300])
        with pytest.raises(ApiError) as over:
            parse_play({"items": many})
        assert list(over.value.fields) == ["items"]
        for bad in (
            [],
            [ids[0]] * 2,
            [RANDOM],
            [ids[0], RANDOM],
            [{"$ne": 1}],
            ids[0],
        ):
            assert fields(self.play(playlist, key="chave-das-ruins", items=bad)) == (400, ["items"]), bad
        done = body_of(self.play(playlist, items=[ids[2], ids[0]]))

        assert (done["added"], self.queue()) == (2, ["https://example.com/antes", video(3), video(1)])


class UndoTest(SongCase):
    def test_o_que_saiu_volta_ao_lugar_da_ultima_a_primeira(self):
        playlist = self.new(songs=(1, 2, 3, 4))
        self.tamper(playlist, 1, isrc=ISRC)
        before, export = self.items(playlist), self.ask("GET", "/export")

        out = body_of(self.change(playlist, 2, *({"op": "remove", "item_id": before[n]["item_id"]} for n in (1, 2, 3))))
        back = [{"op": "add", "ref": gone["ref"], "before_id": gone["before_id"]} for gone in reversed(out["removed"])]

        assert [gone["item_id"] for gone in out["removed"]] == [before[n]["item_id"] for n in (1, 2, 3)]
        assert [item["url"] for item in out["items"]] == [video(1)]
        assert body_of(self.change(playlist, 3, *back))["items"] == before
        items = [body_of(answer)["playlists"][0]["items"] for answer in (export, self.ask("GET", "/export"))]
        assert (items[0], items[0][1]["isrc"], items[0][1]["cover_url"]) == (items[1], ISRC, THUMB)

    def test_o_ref_do_desfazer_so_guarda(self):
        playlist = self.new(songs=(1,))
        self.tamper(playlist, 0, url="https://proibida.bandcamp.com/track/a")
        item = self.items(playlist)[0]["item_id"]
        ref = body_of(self.change(playlist, 2, {"op": "remove", "item_id": item}))["removed"][0]["ref"]

        def queue(ref):
            headers = {"Idempotency-Key": f"chave-{ref}"[:30]}
            return self.api("POST", "/player/queue", session=self.mine, body={"items": [{"ref": ref}]}, headers=headers)

        asked, unknown = queue(ref), queue("nunca-existiu")
        same = [{**body_of(answer)["error"], "request_id": ""} for answer in (asked, unknown)]
        assert (asked.code, same[0]) == (unknown.code, same[1])
        assert (asked.code >= 400, self.queue()) == (True, ["https://example.com/antes"])
        assert self.change(playlist, 3, {"op": "add", "ref": ref}).code == 200
        assert self.items(playlist)[0]["item_id"] == item
        assert error_code(self.play(playlist)) == "url_refused"  # a playlist confere o endereço, e a música não toca

    def test_o_ref_do_desfazer_vale_na_estrela_na_lista_e_na_capa_e_so_para_a_dona(self):
        playlist = self.new(songs=(1,))
        item, asked = self.items(playlist)[0]["item_id"], []
        ref = body_of(self.change(playlist, 2, {"op": "remove", "item_id": item}))["removed"][0]["ref"]

        async def body(url):
            asked.append(str(url))
            return b"\xff\xd8\xff\xe0" + bytes(20)

        async def images(fmt, data):
            return (b"RIFF\x0e\0\0\0WEBP" + bytes(10),) * 2

        self.cover_body, self.cover_images = body, images
        cover = f"/player/covers/r/{ref}?s=96"
        assert self.star(ref=ref).code == 200
        assert body_of(self.check(refs=[ref]))["refs"] == [ref]
        assert body_of(self.ask("GET", f"?ref={ref}"))["playlists"][0]["has_item"] == item
        assert (self.api("GET", cover, session=self.mine).code, asked) == (200, [THUMB])
        assert fields(self.star(ref=ref, session=self.theirs)) == (400, ["ref"])
        assert body_of(self.check(refs=[ref], session=self.theirs))["refs"] == []
        assert self.api("GET", cover, session=self.theirs).code == 404

    def test_a_musica_de_link_que_nao_vale_mais_sai_e_nao_volta(self):
        playlist = self.new(songs=(1, 2))
        self.tamper(playlist, 0, url="http://127.0.0.1:2333/v4/info")
        ids = [item["item_id"] for item in self.items(playlist)]
        for answer in (
            self.star(**{"from": {"playlist_id": playlist, "item_id": ids[0]}}),
            self.change(playlist, 2, {"op": "add", "from": {"playlist_id": playlist, "item_id": ids[0]}}),
        ):
            assert (answer.code, error_code(answer)) == (422, "url_refused")

        removed = body_of(self.change(playlist, 2, *({"op": "remove", "item_id": item} for item in ids)))["removed"]

        assert removed[0] == {"item_id": ids[0], "ref": None, "before_id": ids[1]}
        assert (removed[1]["ref"] is not None, removed[1]["before_id"]) == (True, None)

    def test_o_apagamento_durante_a_mudanca_nao_deixa_ref(self):
        playlist = self.new(songs=(1,))
        item, change = self.items(playlist)[0]["item_id"], self.ctx.playlists.change

        async def erased_after(*args):
            changed = await change(*args)
            self.store.destroy_api(self.mine)
            self.ctx.player_refs.forget_user(ME)
            return changed

        with patch.object(self.ctx.playlists, "change", erased_after):
            assert error_code(self.change(playlist, 2, {"op": "remove", "item_id": item})) == "session_expired"
        assert self.ctx.player_refs._undo == {}

    def undo_ref(self):
        """O ``ref`` do desfazer de uma música que saiu, e a playlist de onde ela saiu."""
        playlist = self.new(songs=(1,))
        item = self.items(playlist)[0]["item_id"]
        return playlist, body_of(self.change(playlist, 2, {"op": "remove", "item_id": item}))["removed"][0]["ref"]

    def test_o_apagamento_e_o_reset_levam_o_desfazer_da_memoria(self):
        for forget in (lambda: self.store.destroy_user(str(ME)), self.store.forget_all):
            _, ref = self.undo_ref()
            assert ref in self.ctx.player_refs._undo[ME]

            forget()

            assert self.ctx.player_refs._undo == {}
            self.mine = self.new_session()
            assert fields(self.star(ref=ref)) == (400, ["ref"])

    def test_o_desfazer_vale_por_15_minutos(self):
        playlist, ref = self.undo_ref()
        self.clock.advance(15 * 60 - 1)
        assert self.change(playlist, 3, {"op": "add", "ref": ref}).code == 200

        self.clock.advance(1)

        assert fields(self.change(playlist, 4, {"op": "add", "ref": ref})) == (400, ["ref"])

    def test_a_sessao_que_acaba_na_leitura_do_from_nao_diz_se_a_musica_existe(self):
        get = self.ctx.playlists.get

        async def session_ends(*args, **kw):
            self.store.destroy_api(self.mine)
            return await get(*args, **kw)

        with patch.object(self.ctx.playlists, "get", session_ends):
            response = self.star(**{"from": {"playlist_id": RANDOM, "item_id": RANDOM}})

        assert (response.code, error_code(response)) == (401, "session_expired")


class FavoritesTest(SongCase):
    def test_a_estrela_vai_e_volta_por_qualquer_das_formas(self):
        playlist = self.new(songs=(3,))
        self.put_in_call(2)
        saved = {"playlist_id": playlist, "item_id": self.items(playlist)[0]["item_id"]}

        answers = [body_of(self.star(**song)) for song in ({"ref": self.ref(1)}, {"track_id": "m2"}, {"from": saved})]
        again = body_of(self.star(track_id="m2"))

        ids = [item["item_id"] for item in self.items("favorites")]
        assert answers[0] == {"on": True, "id": "favorites", "rev": 1, "count": 1, "item_id": ids[0]}
        assert [answer["item_id"] for answer in answers] == ids
        assert (answers[2]["rev"], again) == (3, {**answers[0], "rev": 3, "count": 3, "item_id": ids[1]})
        assert self.starred() == [video(1), video(2), video(3)]
        assert body_of(self.check(track_ids=["m2", "nada"], refs=[self.ref(4)])) == {
            "rev": 3,
            "track_ids": ["m2"],
            "refs": [],
        }
        second = self.items("favorites")[1]["item_id"]
        off = body_of(self.star(False, track_id="m2"))
        assert (off["rev"], off["count"], off["item_id"], off["removed"][0]["item_id"]) == (4, 2, None, second)
        assert "removed" not in body_of(self.star(False, track_id="m2"))
        undo = {"op": "add", "ref": off["removed"][0]["ref"], "before_id": off["removed"][0]["before_id"]}
        assert self.change("favorites", 4, undo).code == 200
        assert self.starred() == [video(1), video(2), video(3)]
        assert self.items("favorites", session=self.theirs) == []

    @pytest.mark.regression
    def test_a_estrela_sai_pela_musica_guardada_depois_que_ela_saiu_da_call(self):
        self.put_in_call(1)
        item = body_of(self.star(track_id="m1"))["item_id"]
        self.put_in_call(2)

        assert fields(self.star(False, track_id="m1")) == (400, ["track_id"])
        assert self.star(False, **{"from": {"playlist_id": "favorites", "item_id": item}}).code == 200
        assert self.starred() == []

    def test_antes_da_primeira_estrela_elas_aparecem_vazias_e_nada_e_gravado(self):
        listed, opened = body_of(self.ask("GET"))["playlists"], body_of(self.ask("GET", "/favorites"))

        assert listed == [
            {
                "id": "favorites",
                "name": "Minhas favoritas",
                "favorites": True,
                "rev": 0,
                "created_at": None,
                "updated_at": None,
                "count": 0,
                "duration_ms": 0,
                "cover_items": [],
            }
        ]
        assert (opened["rev"], opened["items"]) == (0, [])
        assert body_of(self.ask("GET", "/export"))["playlists"] == []
        assert fields(self.change("favorites", 0, {"op": "add", "ref": self.ref(1)})) == (400, ["rev"])
        early = self.change("favorites", 1, {"op": "add", "ref": self.ref(1)})
        assert (early.code, body_of(early)["error"]["current_version"]) == (409, "0")
        assert self.table().count_documents({}) == 0

    def test_sao_uma_playlist_que_nao_muda_de_nome_nem_e_apagada(self):
        for n in (1, 2):
            self.star(ref=self.ref(n))
        first, second = [item["item_id"] for item in self.items("favorites")]
        rename = {"op": "rename", "name": "Outra"}

        for rev in (1, 2):
            denied = [
                self.change("favorites", rev, {"op": "remove", "item_id": first}, rename),
                self.ask("DELETE", "/favorites", {"rev": rev}),
            ]
            assert [(answer.code, error_code(answer)) for answer in denied] == [(403, "forbidden")] * 2
        same = body_of(self.change("favorites", 2, {"op": "add", "ref": self.ref(1)}))
        moved = body_of(self.change("favorites", 2, {"op": "move", "item_id": second, "before_id": first}))
        copy = body_of(self.ask("POST", "/favorites/copy"))
        played = body_of(self.play("favorites"))

        assert (same["rev"], len(same["items"])) == (2, 2)
        assert ([item["item_id"] for item in moved["items"]], moved["rev"]) == ([second, first], 3)
        assert (copy["name"], copy["favorites"], copy["count"]) == ("Minhas favoritas (2)", False, 2)
        assert (played["added"], self.queue()[1:]) == (2, [video(2), video(1)])
        exported = body_of(self.ask("GET", "/export"))["playlists"]
        assert [(p["id"], p["favorites"]) for p in exported] == [("favorites", True), (copy["id"], False)]

    def test_com_todas_as_playlists_a_primeira_estrela_cabe_e_cheias_nada_sai(self):
        for _ in range(3):
            self.new()
        answers = [self.star(ref=self.ref(n)) for n in range(5)]

        assert [answer.code for answer in answers] == [200] * 5
        assert fields(self.star(ref=self.ref(5))) == (400, ["limit"])
        assert self.starred() == [video(n) for n in range(5)]

    def test_a_estrela_nao_mexe_nos_favoritos_do_play(self):
        old = {"_id": str(ME), "fav_links": {"Minha": {"url": LIST}}}
        table = self.pool.database._connect["global"]["users"]
        table.insert_one(dict(old))

        self.star(ref=self.ref(1))
        self.star(False, ref=self.ref(1))

        assert [dict(doc) for doc in table.find()] == [old]

    def test_as_estragadas_ficam_como_estao(self):
        self.star(ref=self.ref(1))
        self.table().update_one({"_id": MINE}, {"$set": {"items": ["lixo"]}})
        before = dict(self.table().find_one({"_id": MINE}))

        answers = [self.star(ref=self.ref(2)), self.check(refs=[self.ref(1)]), self.ask("GET", "/favorites")]

        assert [(answer.code, error_code(answer)) for answer in answers] == [(503, "bot_unavailable")] * 3
        assert body_of(self.ask("GET"))["playlists"] == []
        assert dict(self.table().find_one({"_id": MINE})) == before

    @pytest.mark.regression
    def test_um_campo_que_nao_e_texto_nao_e_regravado_vazio(self):
        self.star(ref=self.ref(1))
        self.tamper(MINE, 0, url=[video(1)])
        before = dict(self.table().find_one({"_id": MINE}))

        response = self.star(ref=self.ref(2))

        assert (response.code, error_code(response)) == (503, "bot_unavailable")
        assert dict(self.table().find_one({"_id": MINE})) == before

    def test_o_apagamento_enquanto_a_estrela_espera_nao_deixa_nada(self):
        locks, tombstones = self.pool.user_locks, self.pool.erasure_tombstones
        lock = locks.lock

        @asynccontextmanager
        async def erased_first(user_id):
            async with lock(user_id):
                tombstones.mark(user_id)
                yield

        with patch.object(locks, "lock", erased_first):
            response = self.star(ref=self.ref(1))

        assert (response.code, error_code(response)) == (401, "session_expired")
        assert self.table().count_documents({}) == 0

    def test_o_apagamento_enquanto_a_musica_de_outra_playlist_e_lida_nao_a_traz_de_volta(self):
        source, target, get = self.new(songs=(1,)), self.new("Outra"), self.ctx.playlists.get
        song = {"from": {"playlist_id": source, "item_id": self.items(source)[0]["item_id"]}}

        async def erased_after(user_id, playlist_id, **kw):
            found = await get(user_id, playlist_id, **kw)
            if playlist_id == source:
                self.pool.erasure_tombstones.mark(user_id)
                self.clock.advance(1)
            return found

        for ask in (lambda: self.star(**song), lambda: self.change(target, 1, {"op": "add", **song})):
            with patch.object(self.ctx.playlists, "get", erased_after):
                assert error_code(ask()) == "session_expired"
        assert (self.starred(), self.items(target)) == ([], [])

    def test_a_consulta_confere_o_pedido_e_passa_uma_vez_pela_fila(self):
        for ids, bad in (
            ({}, ["refs", "track_ids"]),
            ({"track_ids": [], "refs": []}, ["refs", "track_ids"]),
            ({"track_ids": [f"m{n}" for n in range(201)]}, ["track_ids"]),
            ({"refs": [f"r{n}" for n in range(301)]}, ["refs"]),
            ({"refs": ["a", "a"]}, ["refs"]),
            ({"track_ids": [{"$ne": 1}]}, ["track_ids"]),
        ):
            assert fields(self.check(**ids)) == (400, bad), ids

        passes = []

        class Counted(deque):
            def __iter__(self):
                passes.append(1)
                return super().__iter__()

        self.star(ref=self.ref(7))
        self.put_in_call(*range(200))
        self.world.player.queue = Counted(self.world.player.queue)
        passes.clear()
        found = body_of(self.check(track_ids=[f"m{n}" for n in range(200)]))

        assert (found["track_ids"], len(passes)) == (["m7"], 1)

    def test_a_consulta_tem_o_proprio_limite(self):
        codes = [self.check(refs=["a"]).code for _ in range(61)]

        assert codes == [200] * 60 + [429]
        assert (self.ask("GET").code, self.check(refs=["a"], session=self.theirs).code) == (200, 200)


class FavoritesIdTest(SongCase):
    limits = Limits(9, 5)

    @pytest.fixture(autouse=True)
    def _logs(self, caplog):
        caplog.set_level(logging.DEBUG)
        self.caplog = caplog

    def walk(self, playlist, item=RANDOM):
        """Toda rota que recebe um id de playlist: o status e o erro de cada uma."""
        song = {"from": {"playlist_id": playlist, "item_id": item}}
        cover = f"/player/covers/p/{playlist}.{item}?s=96"
        answers = [
            self.ask("GET", f"/{playlist}"),
            self.change(playlist, 1, {"op": "rename", "name": "Tomada"}),
            self.change(playlist, 1, {"op": "remove", "item_id": item}),
            self.ask("DELETE", f"/{playlist}", {"rev": 1}),
            self.ask("POST", f"/{playlist}/copy"),
            self.play(playlist, key="chave-do-passeio"),
            self.star(**song),
            self.api("GET", cover, session=self.mine),
        ]
        return [(answer.code, {**body_of(answer)["error"], "request_id": ""}) for answer in answers]

    def test_o_id_do_banco_responde_como_um_sorteado(self):
        self.star(ref=self.ref(1))
        self.star(ref=self.ref(1, OTHER), session=self.theirs)
        mine, hers = (self.items("favorites", session=who)[0]["item_id"] for who in (self.mine, self.theirs))

        answers = [self.walk(RANDOM), self.walk(MINE, mine), self.walk(HERS, hers)]

        assert answers[0] == answers[1] == answers[2]
        assert [code for code, _ in answers[0]] == [404] * 6 + [400, 404]
        assert self.table().count_documents({}) == 2

    def test_o_id_do_banco_nao_sai_em_resposta_nem_em_log(self):
        bodies = [self.star(ref=self.ref(1))]
        item = self.items("favorites")[0]["item_id"]
        bodies += [
            self.ask("GET", f"?ref={self.ref(1)}"),
            self.ask("GET", "/favorites"),
            self.ask("GET", "/export"),
            self.check(refs=[self.ref(1)]),
            self.ask("POST", "/favorites/copy"),
            self.play("favorites"),
            self.change("favorites", 9, {"op": "remove", "item_id": item}),
        ]
        for name, error in (("query_data", OSError(MINE)), ("save_doc_cas", OSError(MINE))):
            with patch.object(self.pool.database, name, side_effect=error):
                bodies += [self.star(ref=self.ref(2)), self.ask("GET", "/favorites")]
        with patch.object(self.ctx.playlists, "star", side_effect=RuntimeError("falha")):
            bodies.append(self.star(ref=self.ref(2)))
        self.table().update_one({"_id": MINE}, {"$set": {"rev": "1"}})
        bodies.append(self.ask("GET", "/favorites"))

        assert {answer.code for answer in bodies} == {200, 201, 409, 500, 503}
        assert not any(MINE in answer.body.decode() for answer in bodies)
        assert MINE not in self.caplog.text and "/playlists/favorites" in self.caplog.text
