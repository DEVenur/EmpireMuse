"""A leitura de um JSON de fora com corpo limitado: o servidor do outro lado não escolhe quanta memória gastamos nem para onde seguimos."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import aiohttp

MAX_BODY = 512 * 1024


async def read_json(url: str, query: Mapping[str, Any], timeout_s: float) -> Any:
    """O JSON de ``url``. Levanta ``aiohttp.ClientError`` (rede, 429, 5xx, redirecionamento), ``TimeoutError`` ou ``ValueError`` (corpo grande demais ou
    que não é JSON). Um 4xx passa: as APIs explicam o erro no corpo. A mensagem do erro pode trazer a URL, que pode ter a chave (R-12): quem chama
    registra só o tipo."""
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, params=query, allow_redirects=False) as response:
            if response.status >= 500 or response.status == 429 or 300 <= response.status < 400:
                raise aiohttp.ClientResponseError(response.request_info, response.history, status=response.status)
            body = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                body.extend(chunk)
                if len(body) > MAX_BODY:
                    raise ValueError("corpo grande demais")
    try:
        return json.loads(bytes(body))
    except RecursionError:  # "[" × 100 000
        raise ValueError("JSON fundo demais") from None
