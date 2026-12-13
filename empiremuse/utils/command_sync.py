"""Sincronização segura dos comandos da aplicação no Discord (o principal publica os seus; a reserva fica sem nenhum).

O PUT em lote troca TODOS os tipos de comando, inclusive o de entrada da Activity (tipo 4, criado pelo Discord quando Activities é
ligado), e o disnake 2.12 não conhece esse tipo: engole a recusa e levanta ``TypeError`` até na resposta de um PUT que deu certo. Por
isso a leitura, o envio e a conferência usam o JSON cru, e o arquivo de marca só é gravado depois da conferência.

As decisões (primeira metade) não fazem E/S. O ``http`` do disnake já espera o ``Retry-After`` do 429 e não repete os outros 4xx. Não há
prazo em volta das chamadas de propósito: cancelar o disnake durante a espera de um 429 global deixaria todo o HTTP do bot parado.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import disnake
from disnake.app_commands import ApplicationCommand, application_command_factory

from empiremuse import paths
from empiremuse.serialization.files import write_private_atomic

if TYPE_CHECKING:
    from disnake.app_commands import APIApplicationCommand

    from empiremuse.utils.client import BotCore

logger = logging.getLogger(__name__)

Payload = dict[str, Any]
Scope = int | None  # id do servidor de teste; ``None`` = comandos globais

OWN_TYPES = frozenset({1, 2, 3})  # barra, usuário e mensagem: os que o bot publica
ENTRY_POINT_TYPE = 4  # só o Discord e uma ação própria do dono mexem nele
READ_ONLY_FIELDS = frozenset({"id", "application_id", "guild_id", "version", "name_localized", "description_localized"})


class SyncError(Exception):
    """A sincronização parou sem marcar nada; o texto pode ir para o log e para o dono."""


# ---------------------------------------------------------------------- decisões (sem E/S)


def command_type(command: Mapping[str, Any]) -> int:
    return command.get("type", 1)  # o campo é opcional na API e o padrão é 1


def check_published(raw: object) -> list[Payload]:
    """A lista recebida do Discord, se só tem tipos conhecidos; senão ``SyncError``: um PUT apagaria o que não sabemos preservar."""
    if not isinstance(raw, list) or not all(isinstance(command, dict) for command in raw):
        raise SyncError("o Discord respondeu algo que não é uma lista de comandos")
    unknown = {command_type(command) for command in raw} - OWN_TYPES - {ENTRY_POINT_TYPE}
    if unknown:
        raise SyncError(f"há comando de tipo desconhecido na aplicação ({', '.join(sorted(map(str, unknown)))})")
    return raw


def parse_own(published: Iterable[Payload]) -> list[APIApplicationCommand]:
    """Os comandos publicados dos tipos que o disnake conhece, no formato dele."""
    return [application_command_factory(command) for command in published if command_type(command) in OWN_TYPES]


def changed_names(desired: Iterable[ApplicationCommand], published: Iterable[Payload]) -> list[str]:
    """Os comandos novos, alterados ou a remover. Vale a igualdade do disnake, que já desconta os padrões que o Discord preenche."""
    wanted = {(command.type, command.name): command for command in desired}
    current = {(command.type, command.name): command for command in parse_own(published)}
    return sorted(key[1] for key in wanted.keys() | current.keys() if wanted.get(key) != current.get(key))


def build_payload(desired: Iterable[ApplicationCommand], published: Iterable[Payload]) -> list[Payload]:
    """O corpo do PUT: os nossos comandos mais cada comando de entrada como veio, sem os campos que só o Discord escreve."""
    entry_points = [
        {field: value for field, value in command.items() if field not in READ_ONLY_FIELDS}
        for command in published
        if command_type(command) == ENTRY_POINT_TYPE
    ]
    return [*(dict(command.to_dict()) for command in desired), *entry_points]


def check_answer(sent: Iterable[Payload], answer: object) -> list[Payload]:
    """A resposta do PUT, se traz os mesmos nomes e tipos enviados (o de entrada incluído); senão ``SyncError``."""
    published = check_published(answer)
    identities = [Counter((command_type(c), c.get("name")) for c in commands) for commands in (sent, published)]
    if identities[0] != identities[1]:
        raise SyncError("a resposta do Discord não traz os mesmos comandos enviados")
    return published


def commands_hash(commands: Iterable[Mapping[str, Any]]) -> str:
    ordered = sorted(commands, key=lambda command: (command_type(command), str(command.get("name"))))
    return hashlib.sha256(json.dumps(ordered, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def encode_marker(digest: str, synced_at: datetime.datetime) -> bytes:
    return json.dumps({"hash": digest, "synced_at": synced_at.isoformat(timespec="seconds")}).encode()


def decode_marker(raw: bytes) -> str | None:
    """O hash da última sincronização conferida. Lê também o formato antigo (a lista dos comandos); ilegível = ``None``."""
    try:
        marker = json.loads(raw)
    except ValueError:
        return None
    if isinstance(marker, list) and all(isinstance(command, dict) for command in marker):
        return commands_hash(marker)
    digest = marker.get("hash") if isinstance(marker, dict) else None
    return digest if isinstance(digest, str) else None


def describe_failure(error: Exception) -> str:
    """Motivo curto, sem o corpo da resposta."""
    if isinstance(error, SyncError):
        return str(error)
    if isinstance(error, disnake.HTTPException):
        return f"o Discord respondeu HTTP {error.status}, código {error.code}"
    return f"erro inesperado: {type(error).__name__}"


# ---------------------------------------------------------------------- Discord e arquivo de marca


def marker_path(bot: BotCore) -> Path:
    return paths.RUNTIME_DIR / ".app_commands_sync_data" / f"{bot.user.id}.json"


async def already_cleared(bot: BotCore) -> bool:
    """A marca diz que esta aplicação já ficou sem comandos nossos."""
    try:
        raw = await asyncio.to_thread(marker_path(bot).read_bytes)
    except OSError:
        return False
    return decode_marker(raw) == commands_hash([])


def _cache(bot: BotCore, scope: Scope, published: Iterable[Payload]) -> None:
    """Preenche o cache do disnake (menções ``</play:id>``): com um tipo 4 na aplicação, a leitura dele falha e o deixa vazio."""
    commands = {command.id: command for command in parse_own(published)}
    if scope is None:
        bot._connection._global_application_commands = commands
    else:
        bot._connection._guild_application_commands[scope] = commands


async def _read(bot: BotCore, scope: Scope) -> list[Payload]:
    if scope is None:
        return check_published(await bot.http.get_global_commands(bot.application_id))
    return check_published(await bot.http.get_guild_commands(bot.application_id, scope))


async def _write(bot: BotCore, scope: Scope, payload: list[Payload]) -> list[Payload]:
    if scope is None:
        return check_answer(payload, await bot.http.bulk_upsert_global_commands(bot.application_id, payload))
    return check_answer(payload, await bot.http.bulk_upsert_guild_commands(bot.application_id, scope, payload))


async def _sync_scope(bot: BotCore, scope: Scope, desired: Sequence[ApplicationCommand]) -> None:
    """Lê, compara e, só se algo mudou, envia e confere. Qualquer dúvida levanta antes do PUT ou antes da marca."""
    for command in desired:
        command.localize(bot.i18n)
    published = await _read(bot, scope)
    _cache(bot, scope, published)
    changed = changed_names(desired, published)
    if not changed:
        return
    published = await _write(bot, scope, build_payload(desired, published))
    _cache(bot, scope, published)
    logger.info(
        "Bot %s: comandos atualizados no Discord (%s): %s",
        bot.identifier,
        "globais" if scope is None else f"servidor {scope}",
        ", ".join(changed),
    )


async def sync_commands(bot: BotCore, scopes: Mapping[Scope, Sequence[ApplicationCommand]]) -> list[str]:
    """Deixa cada escopo só com os comandos dados (e o de entrada, se houver) e grava a marca se todos deram certo.

    Devolve os motivos das falhas. Com falha, a marca antiga fica, o bot segue no ar e a próxima subida (ou o ``recarregar``) tenta de
    novo. A trava é a do próprio disnake: uma sincronização por vez e nunca junto com a leitura que ele faz ao conectar.
    """
    failures: list[str] = []
    async with bot._sync_queued:
        for scope, desired in scopes.items():
            try:
                await _sync_scope(bot, scope, desired)
            except Exception as error:  # noqa: BLE001 - vira erro no log e aviso ao dono; o bot segue no ar
                where = "comandos globais" if scope is None else f"comandos do servidor {scope}"
                failures.append(f"{where}: {describe_failure(error)}")
                logger.error("Bot %s: %s não sincronizados", bot.identifier, failures[-1], exc_info=error)
        if not failures:
            await _save_marker(bot, scopes)
    return failures


async def _save_marker(bot: BotCore, scopes: Mapping[Scope, Sequence[ApplicationCommand]]) -> None:
    sent = [dict(command.to_dict()) for desired in scopes.values() for command in desired]
    marker = encode_marker(commands_hash(sent), datetime.datetime.now(datetime.UTC))
    try:
        await asyncio.to_thread(write_private_atomic, marker_path(bot), marker)
    except OSError:
        logger.exception("Falha ao gravar os dados da sincronização dos comandos")
