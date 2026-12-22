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
web_app.start(types.SimpleNamespace(panel_api_server=types.SimpleNamespace(stop=lambda: None)), {"PORT": 0})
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
