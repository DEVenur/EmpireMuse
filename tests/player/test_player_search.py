"""A busca e o "adicionar por URL" do player: vagas (PT-23), motores ligados, atalhos conferidos de novo (PT-26) e ``ref`` de quem buscou
(PT-32). Sem rede: o nó é um dublê com a forma do de verdade."""

import asyncio
import logging

import pytest

from empiremuse.player.refs import RefStore
from empiremuse.player.results import Actor, Refused
from empiremuse.player.search import LINK_CHECKS, REQUEST_MAX_S, RESOLVE_WAIT_S, SEARCH_WAIT_S, PlayerSearch
from empiremuse.player.seats import Seats
from empiremuse.utils.url_guard import UnsafeUrl
from tests.support.audio_node import AudioNode, Listing
from tests.support.live_world import LiveWorld, join_pools, tune

pytestmark = pytest.mark.critical

VIDEO = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
SHORT = "https://on.soundcloud.com/abc"


class Room:
    """Servidores com uma call cada, o mesmo pool e um nó só."""

    def __init__(self, *people, node=None, locations=None, unsafe=(), **waits):
        self.node = node or AudioNode("ytsearch", "scsearch", sources=("youtube", "soundcloud"))
        self.worlds = [LiveWorld(who, guild_id=n, queue=[]) for n, who in enumerate(people or [(1, 2)], 1)]
        self.pool = join_pools(*self.worlds)
        self.pool.spotify = self.pool.deezer = None
        for world in self.worlds:
            world.bot.music.nodes = {"n": self.node}
        self.opened, self.guarded = [], []
        self.refs = RefStore(lambda: 0.0)

        async def location(url):
            self.opened.append(url)
            return (locations or {}).get(url)

        async def guard(url):
            self.guarded.append(url)
            if url in unsafe:
                raise UnsafeUrl("address")

        self.do = PlayerSearch(self.pool, self.refs, location=location, guard=guard, **waits)


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


def codes(answers):
    return [answer.code if isinstance(answer, Refused) else "ok" for answer in answers]


def test_vinte_pessoas_buscam_e_no_maximo_quatro_pedidos_ficam_em_voo():
    async def run():
        room = Room(*[range(call * 10, call * 10 + 5) for call in range(1, 5)])
        room.node.answers = {"ytsearch": [tune("a", 0)]}
        room.node.gate = asyncio.Event()
        people = [uid for world in room.worlds for uid in world.people]
        tasks = [asyncio.create_task(room.do.search(Actor(uid), "música", ["youtube"])) for uid in people]
        await settle()
        flying = room.node.flying
        room.node.gate.set()
        answers = await asyncio.gather(*tasks)
        assert (len(people), flying, room.node.most) == (20, 4, 4)
        assert codes(answers) == ["ok"] * 20

    asyncio.run(run())


def test_uma_call_usa_no_maximo_duas_vagas_e_nao_segura_a_outra():
    async def run():
        room = Room((1, 2, 3), (4,))
        room.node.gate = asyncio.Event()
        tasks = [asyncio.create_task(room.do.search(Actor(uid), f"m{uid}", ["youtube"])) for uid in (1, 2, 3, 4)]
        await settle()
        asked = list(room.node.asked)
        room.node.gate.set()
        await asyncio.gather(*tasks)
        assert asked == ["ytsearch:m1", "ytsearch:m2", "ytsearch:m4"]

    asyncio.run(run())


def test_um_pedido_novo_cancela_o_anterior_da_mesma_pessoa():
    async def run():
        room = Room()
        room.node.gate = asyncio.Event()
        first = asyncio.create_task(room.do.search(Actor(1), "um", ["youtube"]))
        await settle()
        second = asyncio.create_task(room.do.resolve(Actor(1), VIDEO))
        await settle()
        flying = room.node.flying
        room.node.answers = {VIDEO: [tune("a", 0)]}
        room.node.gate.set()
        old, new = await asyncio.gather(first, second)
        assert flying == 2  # o nó não sabe que ninguém espera o primeiro
        assert old == Refused("busy", {"reason": "replaced"})
        assert new["kind"] == "track"

    asyncio.run(run())


def jump(seconds):
    """O relógio do laço anda sem esperar."""
    loop, now = asyncio.get_running_loop(), asyncio.get_running_loop().time
    loop.time = lambda: now() + seconds


@pytest.mark.regression
def test_quinze_buscas_seguidas_nao_passam_das_vagas_e_a_troca_responde_logo():
    async def run():
        room = Room()
        room.node.gate = asyncio.Event()
        tasks = []
        for n in range(15):
            tasks.append(asyncio.create_task(room.do.search(Actor(1), f"m{n}", ["youtube"])))
            await settle()
        replaced = codes([task.result() for task in tasks[:-1]])  # todas já responderam, com o nó ainda parado
        flying = room.node.flying
        room.node.gate.set()
        last = await tasks[-1]
        assert (replaced, flying, room.node.most) == (["busy"] * 14, 2, 2)
        assert last["results"][0]["status"] == "ok"
        assert room.do._seats.busy == 0

    asyncio.run(run())


@pytest.mark.regression
def test_a_busca_que_passou_do_prazo_segura_a_vaga_ate_o_no_terminar_ou_o_teto():
    async def run():
        room = Room()
        room.node.gate = asyncio.Event()
        task = asyncio.create_task(room.do.search(Actor(1), "um", ["youtube", "soundcloud"]))
        await settle()
        jump(SEARCH_WAIT_S)
        late = await task
        held = room.do._seats.busy
        jump(REQUEST_MAX_S)  # o nó nunca responde
        await settle()
        assert [result["status"] for result in late["results"]] == ["timeout"] * 2
        assert (held, room.do._seats.busy, room.node.flying) == (1, 0, 0)

    asyncio.run(run())


def test_o_link_tem_quinze_segundos_no_total():
    async def run():
        room = Room()
        room.node.gate = asyncio.Event()
        task = asyncio.create_task(room.do.resolve(Actor(1), VIDEO))
        await settle()
        jump(RESOLVE_WAIT_S - 1)
        await settle()
        before = task.done()
        jump(1)
        await settle()
        assert (before, task.done()) == (False, True)
        assert task.result() == Refused("node_unavailable", {"reason": "timeout"})
        room.node.gate.set()

    asyncio.run(run())


def test_sem_vaga_no_prazo_a_resposta_e_busy_e_a_vaga_nao_se_perde():
    async def run():
        room = Room((1, 2, 3), resolve_wait_s=60, search_wait_s=0)
        room.node.gate = asyncio.Event()
        holding = [asyncio.create_task(room.do.resolve(Actor(uid), VIDEO)) for uid in (1, 2)]
        await settle()
        late = await room.do.search(Actor(3), "tarde", ["youtube"])
        room.node.gate.set()
        await asyncio.gather(*holding)
        assert late == Refused("busy", {"reason": "timeout"})
        assert room.do._seats.busy == 0

    asyncio.run(run())


def test_quem_desiste_na_fila_ou_com_a_vaga_na_mao_nao_a_leva():
    async def run():
        seats, order = Seats(1, 1), []

        async def use(name, gate):
            async with seats.hold("call", []):
                order.append(name)
                await gate.wait()

        open_, closed = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(use("a", closed))
        waiting = [asyncio.create_task(use(name, open_)) for name in "bcd"]
        await settle()
        waiting[0].cancel()  # ainda na fila
        await settle()
        first.cancel()
        await asyncio.sleep(0)  # a vaga passou para "c", que ainda não acordou
        waiting[1].cancel()
        open_.set()
        await asyncio.gather(first, *waiting, return_exceptions=True)
        assert order[0] == "a" and order[-1] == "d" and seats.busy == 0

    asyncio.run(run())


def test_a_falha_e_a_demora_de_um_motor_nao_tiram_os_outros():
    async def run():
        room = Room(node=AudioNode("ytsearch", "scsearch", "dzsearch", "bcsearch"))
        room.node.answers = {
            "ytsearch": [tune(str(n), 0) for n in range(15)],
            "scsearch": OSError("falha do site"),
        }
        ask = room.node.get_tracks

        async def slow(query, **kw):
            if query.startswith("dzsearch"):
                await settle()  # os outros já responderam
                jump(SEARCH_WAIT_S)
                await asyncio.Event().wait()
            return await ask(query, **kw)

        room.node.get_tracks = slow
        found = await room.do.search(Actor(1), "música", ["youtube", "soundcloud", "deezer", "bandcamp"])
        assert [(r["engine"], r["status"], len(r["items"])) for r in found["results"]] == [
            ("youtube", "ok", 10),
            ("soundcloud", "failed", 0),
            ("deezer", "timeout", 0),
            ("bandcamp", "ok", 0),
        ]

    asyncio.run(run())


def test_os_motores_sao_os_ligados_nos_nos_que_respondem():
    room = Room(node=AudioNode("scsearch", "ytsearch", "spsearch", "outro"))
    down = AudioNode("dzsearch")
    down.is_available = False
    room.worlds[0].bot.music.nodes["fora"] = down

    assert room.do.engines(Actor(1)) == ["youtube", "soundcloud", "spotify"]
    for engine in ("deezer", "inventado"):
        assert asyncio.run(room.do.search(Actor(1), "x", ["youtube", engine])) == Refused("engine_unavailable")
    assert room.node.asked == []


def test_quem_nao_esta_em_call_nao_busca_e_quem_esta_sem_player_busca_pelo_bot_livre():
    room = Room()
    room.worlds[0].without_player()

    assert room.do.engines(Actor(1)) == ["youtube", "soundcloud"]
    assert room.do.engines(Actor(99)) == Refused("not_in_voice")
    assert room.do.engines(Actor(1, "activity", 77)) == Refused("not_in_voice")
    room.worlds[0].gateway = False
    assert room.do.engines(Actor(1)) == Refused("bot_unavailable")


def test_o_ref_e_so_de_quem_buscou_e_o_resultado_nao_leva_a_faixa_do_no():
    room = Room()
    room.node.answers = {"ytsearch": [tune("a", 0, url=VIDEO)]}
    found = asyncio.run(room.do.search(Actor(1), "música", ["youtube"]))
    item = found["results"][0]["items"][0]

    assert item["requester"] is None and item["url"] == VIDEO
    assert room.refs.take(1, [item["ref"]])[0].single_title == "Música a"
    assert room.refs.take(2, [item["ref"]]) is None


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("https://soundcloud.com/artista/faixa?utm=x", "track"),
        (
            f"https://soundcloud.com/artista/faixa?utm={'x' * 1900}",
            "track",
        ),  # o limite do que a pessoa digita não vale aqui
        (f"https://soundcloud.com/artista/faixa?utm={'x' * 2048}", "url_refused"),
        ("https://example.com/faixa", "url_refused"),
        ("http://soundcloud.com/artista/faixa", "url_refused"),
        ("https://soundcloud.com./artista/faixa", "url_refused"),
        ("https://SOUNDCLOUD.com.example.com/artista/faixa", "url_refused"),
        ("https://127.0.0.1/faixa", "url_refused"),
        ("https://soundcloud.com/artista", "url_refused"),
        ("https://spotify.link/outro", "url_refused"),
        ("/relativo", "url_refused"),
        (None, "no_results"),
    ],
)
def test_o_destino_do_atalho_passa_de_novo_pela_lista(location, expected):
    room = Room(locations={SHORT: location})
    room.node.answers = {"https://soundcloud.com/artista/faixa": [tune("a", 0)]}
    answer = asyncio.run(room.do.resolve(Actor(1), SHORT))

    assert room.opened == [SHORT]  # um salto só
    assert (answer.code if isinstance(answer, Refused) else answer["kind"]) == expected
    asked = ["https://soundcloud.com/artista/faixa"] if expected == "track" else []
    assert room.node.asked == room.guarded == asked


def test_o_link_recusado_nao_chega_ao_no_nem_ao_dns():
    room = Room(unsafe={VIDEO})
    answers = [asyncio.run(room.do.resolve(Actor(1), url)) for url in ("https://example.com/a.mp3", VIDEO)]

    assert codes(answers) == ["url_refused"] * 2
    assert (room.guarded, room.opened, room.node.asked) == ([VIDEO], [], [])


def artists(*names):
    return [f"https://{name}.bandcamp.com/track/a" for name in names]


def test_os_links_guardados_sao_conferidos_dois_sites_por_vez_no_bot_inteiro():
    async def scene():
        room, gate, now, most = Room(), asyncio.Event(), [0], [0]

        async def guard(url):
            now[0] += 1
            most[0] = max(most[0], now[0])
            await gate.wait()
            now[0] -= 1
            if "ruim" in url:
                raise UnsafeUrl("address")

        room.do._guard = guard
        first = asyncio.create_task(room.do.unsafe_links(artists("a", "b", "ruim") + artists("a")))
        second = asyncio.create_task(room.do.unsafe_links(artists("c", "d")))
        await settle()
        gate.set()
        return most[0], await first, await second

    assert asyncio.run(scene()) == (LINK_CHECKS, frozenset(artists("ruim")), frozenset())


@pytest.mark.regression
def test_a_maior_playlist_tocando_nao_recusa_o_link_de_outra_pessoa(caplog):
    async def scene():
        room, gate, threads = Room(), asyncio.Event(), asyncio.Semaphore(4)  # as do DNS, que o ``/play`` também usa

        async def guard(url):
            if threads.locked():
                raise UnsafeUrl("fila cheia")  # como o filtro, que recusa o que não consegue conferir
            async with threads:
                if "artista" in url:
                    await gate.wait()
                if "artista7." in url:
                    raise UnsafeUrl("artista7.bandcamp.com")

        room.do._guard = guard
        room.node.answers = {VIDEO: [tune("a", 0)]}
        playlist = artists(*(f"artista{n}" for n in range(500)))
        playing = asyncio.create_task(room.do.unsafe_links(playlist))
        await settle()
        other = codes([await room.do.resolve(Actor(2), VIDEO)])
        gate.set()
        return other, await playing == {playlist[7]}

    assert asyncio.run(scene()) == (["ok"], True)
    assert "1 de 500" in caplog.text and "artista" not in caplog.text


def test_o_site_nao_conferido_no_prazo_fica_de_fora_e_o_que_esperava_a_vaga_desiste():
    async def scene():
        room, gate, asked = Room(links_wait_s=0.01), asyncio.Event(), []

        async def guard(url):
            asked.append(url)
            if "lento" in url:
                await gate.wait()

        room.do._guard = guard
        links = artists("bom", "lento1", "lento2", "nem-pedido")
        unsafe = await room.do.unsafe_links(links)
        held = room.do._link_seats.locked()
        gate.set()
        await settle()
        return unsafe == frozenset(links[1:]), asked == links[:3], held, room.do._link_checks

    assert asyncio.run(scene()) == (True, True, True, set())


def test_video_dentro_de_playlist_pede_a_escolha_sem_gastar_vaga():
    room = Room()
    answer = asyncio.run(room.do.resolve(Actor(1), f"{VIDEO}&list=PLabc"))

    assert answer == {
        "kind": "choice_required",
        "track": VIDEO,
        "playlist": "https://www.youtube.com/playlist?list=PLabc",
    }
    assert room.node.asked == []


def test_a_lista_vem_com_ate_300_refs_e_o_total():
    url = "https://soundcloud.com/artista/sets/disco"
    room = Room()
    room.node.answers = {url: Listing("Disco", [tune(str(n), 0) for n in range(320)])}
    answer = asyncio.run(room.do.resolve(Actor(1), url))

    assert (answer["kind"], answer["name"], answer["total"], len(answer["items"])) == ("list", "Disco", 320, 300)
    assert room.refs.take(1, [answer["items"][0]["ref"], answer["items"][-1]["ref"]]) is not None


def test_o_site_desligado_no_no_e_o_que_ele_responde_viram_codigos():
    room = Room()
    tidal = asyncio.run(room.do.resolve(Actor(1), "https://tidal.com/track/1"))
    nothing = asyncio.run(room.do.resolve(Actor(1), VIDEO))
    room.node.answers = {VIDEO: None}  # o nó respondeu com erro HTTP
    refused = asyncio.run(room.do.resolve(Actor(1), VIDEO))
    room.node.answers = {VIDEO: OSError("falha")}
    broken = asyncio.run(room.do.resolve(Actor(1), VIDEO))
    room.node.is_available = False
    down = asyncio.run(room.do.resolve(Actor(1), VIDEO))

    assert codes([tidal, nothing, refused, broken, down]) == [
        "engine_unavailable",
        "no_results",
        "node_unavailable",
        "node_unavailable",
        "node_unavailable",
    ]


def test_spotify_e_deezer_usam_o_cliente_do_bot_quando_o_no_nao_tem_o_site():
    class Client:
        async def get_tracks(self, *args, search):
            assert search is False
            self.args = args
            return [tune("s", 0)]

    room = Room()
    room.pool.spotify, room.pool.deezer = Client(), Client()
    spotify = asyncio.run(room.do.resolve(Actor(1), "https://open.spotify.com/track/abc?si=x"))
    deezer = asyncio.run(room.do.resolve(Actor(1), "https://www.deezer.com/track/12"))

    assert spotify["kind"] == deezer["kind"] == "track"
    assert room.pool.spotify.args == (room.worlds[0].bot, 1, "https://open.spotify.com/track/abc")
    assert room.pool.deezer.args == (1, "https://www.deezer.com/track/12")


def test_o_apagamento_para_o_pedido_e_descarta_o_que_ele_achou():
    async def run():
        room = Room()
        ref = room.refs.keep(1, [tune("a", 0)])[0]
        room.node.gate = asyncio.Event()
        task = asyncio.create_task(room.do.search(Actor(1), "um", ["youtube"]))
        await settle()
        room.do.forget_user(1)
        answer = await task
        assert codes([answer]) == ["busy"]
        room.node.gate.set()
        await settle()
        assert room.refs.get(1, ref) is None and room.refs._users == {}
        assert room.node.flying == room.do._seats.busy == 0

    asyncio.run(run())


def test_o_texto_e_o_link_nao_vao_ao_log(caplog):
    caplog.set_level(logging.INFO)
    room = Room(unsafe={VIDEO})
    room.node.answers = {"ytsearch": OSError("minha busca secreta")}
    asyncio.run(room.do.search(Actor(1), "minha busca secreta", ["youtube"]))
    asyncio.run(room.do.resolve(Actor(1), VIDEO))

    assert caplog.records
    assert "secreta" not in caplog.text and "dQw4w9WgXcQ" not in caplog.text
