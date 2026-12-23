"""O servidor público limita o trabalho de uma conexão com requisições já enfileiradas."""

import asyncio
from types import SimpleNamespace

import pytest
from tornado.httpserver import HTTPServer
from tornado.testing import bind_unused_port

from empiremuse import web_app


@pytest.mark.asyncio
@pytest.mark.regression
async def test_pipeline_de_healthz_termina_na_primeira_resposta(monkeypatch):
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
            request = b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n"
            writer.write(request + b"\r\n" + request + b"Connection: close\r\n\r\n")
            response = await reader.read()
            assert response.startswith(b"HTTP/1.1 404 ")
            assert response.count(b"HTTP/1.1 ") == 1
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        server.stop()
        await server.close_all_connections()
