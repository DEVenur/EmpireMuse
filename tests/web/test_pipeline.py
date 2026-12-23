"""O servidor público limita o trabalho de uma conexão com requisições já enfileiradas."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from tornado.httpserver import HTTPServer
from tornado.testing import bind_unused_port
from tornado.websocket import websocket_connect

from empiremuse import web_app


@pytest.mark.asyncio
@pytest.mark.regression
@pytest.mark.parametrize(
    ("path", "status", "extra"),
    [("/healthz", 404, ""), ("/ws", 400, ""), ("/ws", 400, "Upgrade: websocket\r\n")],
)
async def test_pipeline_termina_na_primeira_resposta(monkeypatch, path, status, extra):
    sock, port = bind_unused_port()
    servers = []

    def listen(server, *args, **kwargs):
        servers.append(server)
        server.add_socket(sock)

    monkeypatch.setattr(HTTPServer, "listen", listen)
    web_app.run_app(SimpleNamespace(config={"PORT": str(port)}))
    (server,) = servers
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            request = f"GET {path} HTTP/1.1\r\nHost: localhost\r\n{extra}".encode()
            writer.write(request + b"\r\n" + request + b"Connection: close\r\n\r\n")
            response = await reader.read()
            assert response.startswith(f"HTTP/1.1 {status} ".encode())
            assert response.count(b"HTTP/1.1 ") == 1
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        server.stop()
        await server.close_all_connections()


@pytest.mark.asyncio
@pytest.mark.regression
async def test_o_upgrade_de_websocket_segue_aberto(monkeypatch):
    sock, port = bind_unused_port()
    servers = []

    def listen(server, *args, **kwargs):
        servers.append(server)
        server.add_socket(sock)

    monkeypatch.setattr(HTTPServer, "listen", listen)
    web_app.run_app(SimpleNamespace(config={"PORT": str(port)}))
    (server,) = servers
    try:
        client = await websocket_connect(f"ws://127.0.0.1:{port}/ws")
        assert client.headers["Connection"].lower() == "upgrade"
        # a conexão segue usável: uma mensagem sem ids recebe a resposta do relé (fechada no ``open``, a leitura daria None)
        await client.write_message("{}")
        reply = await asyncio.wait_for(client.read_message(), timeout=5)
        assert reply is not None and json.loads(reply)["op"] == "disconnect"
        client.close()
    finally:
        server.stop()
        await server.close_all_connections()
