"""As playlists públicas das contas ligadas: extrator falso (nunca o YouTube nem o Spotify), relógio simulado e as três respostas.

O que mais importa: uma extração que trava não segura o bot nem as outras pessoas (PT-25), e nada volta ao cache depois de esquecido."""

import asyncio
import threading
from types import SimpleNamespace as NS

import pytest
from yt_dlp.utils import DownloadError

from empiremuse.player import linked_lists as module
from empiremuse.player.linked_lists import EMPTY, UNAVAILABLE, LinkedLists, ListedPlaylist, Listing, channel_extractor
from empiremuse.rules.user_connections import Connection
from empiremuse.utils.music.audio_sources.spotify_profile import Profile, ProfilePlaylist, SpotifyProfileReader, Status
from tests.api.support import FakeClock
from tests.support.simulated_loop import DnsThreads, simulated_run

pytestmark = pytest.mark.critical

CHANNEL = "UC" + "a" * 22
YOUTUBE = Connection("youtube", CHANNEL, "Ana", 1, "2024-01-01")
SPOTIFY = Connection("spotify", "ana.silva", "Ana", 1, "2024-01-01")
FESTA = {"url": "https://www.youtube.com/playlist?list=PLfesta00001", "title": "Festa"}


class Threads(DnsThreads):
    """As mesmas threads simuladas, com a falha do extrator chegando ao futuro como numa de verdade."""

    def _end(self, future, answer):
        if isinstance(answer, Exception):
            self.free += 1
            future.set_exception(answer)
            self._start()
        else:
            super()._end(future, answer)


def lists(answer=None, *, seconds=1.0, spotify=None, clock=None):
    asked = []

    def extract(url):
        asked.append(url)
        return answer(url) if callable(answer) else answer

    threads = Threads(2, lambda: seconds() if callable(seconds) else seconds)
    made = LinkedLists(extract, lambda: spotify, clock=clock or FakeClock(), threads=threads)
    return made, asked


def test_so_sai_playlist_do_youtube_com_o_link_montado_pelo_bot():
    entries = [
        FESTA | {"url": FESTA["url"] + "&si=rastreio"},
        FESTA,  # repetida
        {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "title": "um vídeo"},
        {"url": "https://www.youtube.com/playlist?list=RDdQw4w9WgXcQ", "title": "um mix"},
        {"url": "https://example.com/playlist?list=PLfesta00002", "title": "outro site"},
        {"url": "https://soundcloud.com/a/sets/b", "title": "outra fonte"},
        {"url": FESTA["url"] + "2", "title": "\u202e\n"},
        "lixo",
    ]
    made, asked = lists({"entries": entries})

    found = simulated_run(made.read(1, YOUTUBE))

    assert found == Listing(Status.LISTED, (ListedPlaylist("Festa", FESTA["url"]),))
    assert asked == [f"https://www.youtube.com/channel/{CHANNEL}/playlists"]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"entries": []}, EMPTY),
        (DownloadError("ERROR: [youtube:tab] UCx: This channel does not have a playlists tab"), EMPTY),
        (DownloadError("ERROR: [youtube:tab] UCx: HTTP Error 429"), UNAVAILABLE),
        (None, UNAVAILABLE),
        ({"entries": [{"url": "x", "title": "x"}]}, UNAVAILABLE),
    ],
)
def test_sem_lista_a_resposta_e_vazia_ou_indisponivel_e_o_log_nao_tem_a_conta(answer, expected, caplog):
    made, _ = lists(answer)

    assert simulated_run(made.read(1, YOUTUBE)) == expected
    assert "UCx" not in caplog.text and CHANNEL not in caplog.text


def test_a_lista_vale_10_minutos_e_a_falha_1():
    clock, answers = FakeClock(), [{"entries": [FESTA]}, None, {"entries": []}]
    made, asked = lists(lambda _url: answers.pop(0), clock=clock)

    async def scene():
        seen = []
        for wait in (599, 2, 59, 2):
            seen.append((await made.read(1, YOUTUBE)).status)
            clock.advance(wait)
        return [*seen, (await made.read(1, YOUTUBE)).status]

    assert simulated_run(scene()) == ["listed", "listed", "unavailable", "unavailable", "empty"]
    assert len(asked) == 3


def test_o_extrator_que_trava_nao_segura_o_bot_nem_guarda_a_vaga_dos_outros_alem_do_prazo():
    """Duas extrações travadas ocupam as duas threads: as pessoas recebem ``unavailable`` no prazo e o laço continua andando."""
    durations = [3600.0, 3600.0, 1.0]
    made, asked = lists({"entries": [FESTA]}, seconds=lambda: durations.pop(0))

    async def scene():
        loop, ticks = asyncio.get_running_loop(), []

        async def heartbeat():
            while True:
                ticks.append(loop.time())
                await asyncio.sleep(1)

        beat = asyncio.create_task(heartbeat())
        stuck = await asyncio.gather(*(made.read(person, YOUTUBE) for person in (1, 2, 3)))
        beating, stopped_at = len(ticks), loop.time()
        await asyncio.sleep(3600)  # as threads terminam, e as vagas voltam
        beat.cancel()
        return stuck, beating, stopped_at, await made.read(4, YOUTUBE)

    stuck, beating, stopped_at, after = simulated_run(scene())

    assert stuck == [UNAVAILABLE] * 3
    assert (stopped_at, beating) == (module.WAIT_S, 16)  # de 0 a 15 s, sem pular nenhum
    assert len(asked) == 3  # a terceira pessoa nem chegou a uma thread
    assert after.status is Status.LISTED


def test_uma_leitura_por_pessoa_e_outra_pessoa_nao_espera_por_ela():
    made, asked = lists({"entries": [FESTA]}, seconds=2.0)

    async def scene():
        two_tabs = asyncio.gather(made.read(1, YOUTUBE), made.read(1, YOUTUBE))
        other = await made.read(2, YOUTUBE)
        return await two_tabs, other, asyncio.get_running_loop().time()

    (first, second), other, took = simulated_run(scene())

    assert first == second == other
    assert (len(asked), took) == (2, 2.0)


def test_esquecer_a_pessoa_para_a_leitura_em_curso_e_nada_volta_ao_cache():
    made, asked = lists({"entries": [FESTA]}, seconds=2.0)

    async def scene():
        reading = asyncio.create_task(made.read(1, YOUTUBE))
        await asyncio.sleep(1)
        made.forget_user(1)
        gone = await reading
        await asyncio.sleep(5)  # a thread termina depois de esquecida
        kept = dict(made._read)
        await made.read(1, YOUTUBE)
        return gone, kept

    assert simulated_run(scene()) == (None, {})
    assert len(asked) == 2


def test_desligar_o_youtube_nao_para_a_leitura_do_spotify():
    async def read(profile_id, person):
        await asyncio.sleep(2)
        return Profile(Status.LISTED, "Ana", None, (ProfilePlaylist("a" * 22, "Corrida", "https://i.scdn.co/x"),))

    made, _ = lists(spotify=NS(read=read, forget=lambda profile_id: None))

    async def scene():
        reading = asyncio.create_task(made.read(1, SPOTIFY))
        await asyncio.sleep(1)
        made.forget(1, "youtube")
        return await reading

    listing = simulated_run(scene())
    assert listing == Listing(
        Status.LISTED, (ListedPlaylist("Corrida", f"https://open.spotify.com/playlist/{'a' * 22}"),)
    )


@pytest.mark.parametrize("status", [Status.EMPTY, Status.UNAVAILABLE])
def test_as_respostas_do_spotify_sem_lista_passam_como_sao(status):
    async def read(profile_id, person):
        return Profile(status)

    made, _ = lists(spotify=NS(read=read))

    assert simulated_run(made.read(1, SPOTIFY)) == Listing(status)


def test_esquecer_a_pessoa_tira_o_perfil_do_cache_do_leitor():
    clock = FakeClock()
    reader = SpotifyProfileReader(None, fetch=None, clock=clock)
    reader._read["ana.silva"] = reader._read["outra"] = Profile(Status.EMPTY)
    made, _ = lists(spotify=reader, clock=clock)

    async def scene():
        await made.read(1, SPOTIFY)
        made.forget_user(1)

    simulated_run(scene())

    assert set(reader._read) == {"outra"}


def test_o_extrator_de_verdade_tem_prazo_e_nao_escreve_a_conta_na_saida_de_erros(monkeypatch, capfd):
    """O yt-dlp real com a rede cortada: ele falha, e a mensagem com o id do canal não sai do processo."""
    seen, blocked = {}, OSError("sem rede no teste")

    class Ytdl(module.CustomYTDL):
        def __init__(self, params):
            seen.update(params, thread=threading.current_thread().name)
            super().__init__(params)

        def urlopen(self, _request):
            raise blocked

    monkeypatch.setattr(module, "CustomYTDL", Ytdl)
    params = {"extract_flat": True, "quiet": True, "playlist_items": "1-700", "cachedir": False}
    extract = channel_extractor(NS(ytdl=NS(params=params)))

    with pytest.raises(Exception) as failed:
        extract(f"https://www.youtube.com/channel/{CHANNEL}/playlists")

    assert failed.value is blocked or isinstance(failed.value, DownloadError)
    assert (seen["socket_timeout"], seen["extractor_retries"], seen["playlist_items"]) == (5, 0, "1-50")
    out, err = capfd.readouterr()
    assert CHANNEL not in out + err
