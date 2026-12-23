"""``web_app.start`` num processo à parte: o SIGTERM do systemd e do Docker passa pelo mesmo encerramento do Ctrl-C."""

import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]

# a revogação fica pendurada até o encerramento: só o ``finally`` do ``start`` a cancela e conta no log
PROCESSO = """
import asyncio, logging, types
import tornado.ioloop
from empiremuse import web_app
from empiremuse.api import discord_token

logging.basicConfig(level=logging.WARNING)


async def pronto():
    discord_token._revocations.add(asyncio.create_task(asyncio.Event().wait()))
    print("pronto", flush=True)


def run_app(pool, config):
    tornado.ioloop.IOLoop.current().add_callback(pronto)


web_app.run_app = run_app
async def shutdown(code):
    pass

pool = types.SimpleNamespace(exit_code=0, shutdown=shutdown, panel_api_server=types.SimpleNamespace(stop=lambda: None))
web_app.start(pool, {"PORT": 0})
"""


@pytest.mark.skipif(sys.platform == "win32", reason="o laço do Windows não tem add_signal_handler")
def test_sigterm_encerra_pelo_caminho_normal_e_registra_o_que_ficou_sem_revogar():
    processo = subprocess.Popen(
        [sys.executable, "-c", PROCESSO], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    try:
        assert processo.stdout.readline() == "pronto\n"
        processo.send_signal(signal.SIGTERM)
        _, erros = processo.communicate(timeout=60)
    finally:
        if processo.poll() is None:
            processo.kill()
            processo.communicate()

    assert processo.returncode == 0, erros
    assert "1 token(s) do Discord sem revogar" in erros


@pytest.mark.skipif(sys.platform == "win32", reason="o laço do Windows não tem add_signal_handler")
def test_sigterm_grava_antes_de_sair_mesmo_com_executor_preso():
    script = """
import asyncio, threading, types
from empiremuse import web_app

def preso():
    print("pronto", flush=True)
    threading.Event().wait()

async def gravar(exit_code):
    print("gravado", exit_code, flush=True)

def run_app(pool, config):
    loop = web_app.tornado.ioloop.IOLoop.current().asyncio_loop
    loop.call_soon(loop.run_in_executor, None, preso)

web_app.run_app = run_app
pool = types.SimpleNamespace(shutdown=gravar, exit_code=0, killing_state=False)
web_app.start(pool, {"PORT": 0})
"""
    with subprocess.Popen([sys.executable, "-c", script], cwd=ROOT, stdout=subprocess.PIPE, text=True) as process:
        try:
            assert process.stdout.readline() == "pronto\n"
            process.send_signal(signal.SIGTERM)
            # Verifica a gravação após a saída, sem bloquear a leitura.
            assert process.wait(timeout=8) == 0
            assert process.stdout.readline() == "gravado 0\n"
        finally:
            if process.poll() is None:
                process.kill()


def test_saida_do_java_durante_drenagem_nao_inicia_outra_parada(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from empiremuse import web_app
    from empiremuse.utils.client import BotPool

    pool = BotPool.__new__(BotPool)
    pool.lavalink_instance = object()
    pool.shutdown = AsyncMock()
    loop = Mock()
    monkeypatch.setattr(web_app.tornado.ioloop.IOLoop, "instance", lambda: loop)
    monkeypatch.setattr(web_app, "run_app", lambda *a, **kw: None)
    monkeypatch.setattr(
        web_app, "_shutdown_panel", lambda app: asyncio.run(pool._handle_lavalink_exit(pool.lavalink_instance, -15))
    )
    web_app.start(pool, {"PORT": 0})
    pool.shutdown.assert_not_awaited()
