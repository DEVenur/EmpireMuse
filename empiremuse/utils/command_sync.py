"""Sincronização segura dos comandos da aplicação no Discord (o principal publica os seus; a reserva fica sem nenhum).

O PUT em lote troca TODOS os tipos de comando, inclusive o de entrada da Activity (tipo 4, criado pelo Discord quando Activities é
ligado), e o disnake 2.12 não conhece esse tipo: engole a recusa e levanta ``TypeError`` até na resposta de um PUT que deu certo. Por
isso a leitura, o envio e a conferência usam o JSON cru, e o arquivo de marca só é gravado depois da conferência.

As decisões (primeira metade) não fazem E/S. O ``http`` do disnake já espera o ``Retry-After`` do 429 e não repete os outros 4xx. Não há
prazo em volta das chamadas de propósito: cancelar o disnake durante a espera de um 429 global deixaria todo o HTTP do bot parado.
Só o ``BotCore.close`` pode cancelar, porque nada usa o HTTP daquele bot depois dele.

O ``/player`` (Activity) é o único comando publicado servidor por servidor, numa lista que muda. A marca guarda onde ele ficou, e a
sincronização seguinte o tira de quem saiu da lista, apagando só ele (``DELETE`` de um comando): o resto do servidor nem entra no pedido.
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
from empiremuse.rules.activity_command import COMMAND as PLAYER_COMMAND
from empiremuse.rules.text import plain_snippet
from empiremuse.serialization.files import write_private_atomic

if TYPE_CHECKING:
    from disnake.app_commands import APIApplicationCommand

    from empiremuse.utils.client import BotCore

logger = logging.getLogger(__name__)

Payload = dict[str, Any]
Scope = int | None  # id do servidor de teste; ``None`` = comandos globais

OWN_TYPES = frozenset({1, 2, 3})  # barra, usuário e mensagem: os que o bot publica
ENTRY_POINT_TYPE = 4  # só o Discord e uma ação própria do dono mexem nele
# Não voltam no PUT: o que só o Discord escreve e o ``default_permission``, obsoleto.
DROPPED_FIELDS = frozenset(
    {"id", "application_id", "guild_id", "version", "name_localized", "description_localized", "default_permission"}
)
# O bot saiu do servidor (ou nunca esteve nele), ou o comando já não existe: não há o que publicar nem o que tirar.
MISSING_ACCESS, UNKNOWN_GUILD, UNKNOWN_COMMAND = 50001, 10004, 10063
MAX_LISTED = 5  # itens citados numa mensagem de falha
MAX_FAILURE_CHARS = 300
MAX_NAME_CHARS = 32  # o teto do Discord para o nome de um comando


class SyncError(Exception):
    """A sincronização parou sem marcar nada; o texto pode ir para o log e para o dono."""


# ---------------------------------------------------------------------- decisões (sem E/S)


def command_type(command: Mapping[str, Any]) -> int:
    return command.get("type", 1)  # o campo é opcional na API e o padrão é 1


def _listed(items: Sequence[str]) -> str:
    """Os primeiros itens, para uma mensagem que nunca cresce com o que o Discord respondeu."""
    rest = len(items) - MAX_LISTED
    return ", ".join(items[:MAX_LISTED]) + (f" e mais {rest}" if rest > 0 else "")


def check_list(raw: object) -> list[Payload]:
    if not isinstance(raw, list) or not all(isinstance(command, dict) for command in raw):
        raise SyncError("o Discord respondeu algo que não é uma lista de comandos")
    return raw


def check_published(raw: object) -> list[Payload]:
    """A lista recebida do Discord, se só tem tipos conhecidos; senão ``SyncError``: um PUT apagaria o que não sabemos preservar."""
    commands = check_list(raw)
    types = [command_type(command) for command in commands]
    unknown = [kind for kind in types if type(kind) is not int or kind not in OWN_TYPES | {ENTRY_POINT_TYPE}]
    if unknown:
        numbers = sorted({kind for kind in unknown if type(kind) is int})  # só número vai para a mensagem
        raise SyncError(f"há comando de tipo desconhecido na aplicação ({_listed([*map(str, numbers)]) or 'inválido'})")
    return commands


def parse_own(published: Iterable[Payload]) -> list[APIApplicationCommand]:
    """Os comandos publicados dos tipos que o disnake conhece, no formato dele."""
    return [
        application_command_factory({**command, "type": command_type(command)})  # sem o campo, o disnake recusaria
        for command in published
        if command_type(command) in OWN_TYPES
    ]


def changed_names(desired: Iterable[ApplicationCommand], published: Iterable[Payload]) -> list[str]:
    """Os comandos novos, alterados ou a remover. Vale a igualdade do disnake, que já desconta os padrões que o Discord preenche."""
    wanted = {(command.type, command.name): command for command in desired}
    current = {(command.type, command.name): command for command in parse_own(published)}
    return sorted(key[1] for key in wanted.keys() | current.keys() if wanted.get(key) != current.get(key))


def entry_point_payload(command: Payload) -> Payload:
    """O comando de entrada como veio, sem ``DROPPED_FIELDS`` e sem o ``dm_permission`` (obsoleto) quando ``contexts`` já diz onde vale."""
    dropped = DROPPED_FIELDS if command.get("contexts") is None else DROPPED_FIELDS | {"dm_permission"}
    return {field: value for field, value in command.items() if field not in dropped}


def build_payload(desired: Iterable[ApplicationCommand], published: Iterable[Payload]) -> list[Payload]:
    """O corpo do PUT: os nossos comandos mais cada comando de entrada."""
    entry_points = [entry_point_payload(command) for command in published if command_type(command) == ENTRY_POINT_TYPE]
    return [*(dict(command.to_dict()) for command in desired), *entry_points]


def check_answer(sent: Iterable[Payload], answer: object) -> list[Payload]:
    """A resposta do PUT, se traz os mesmos nomes e tipos enviados (o de entrada incluído); senão ``SyncError``."""
    published = check_published(answer)
    expected, received = (Counter((command_type(c), c.get("name")) for c in commands) for commands in (sent, published))
    if expected != received:
        missing = [
            f"tipo {kind} {plain_snippet(name, MAX_NAME_CHARS)}" for kind, name in (expected - received).elements()
        ]
        detail = f"faltam: {_listed(missing)}" if missing else f"{(received - expected).total()} a mais"
        raise SyncError(f"a resposta do Discord não traz os mesmos comandos enviados ({detail})")
    return published


def commands_hash(commands: Iterable[Mapping[str, Any]]) -> str:
    ordered = sorted(commands, key=lambda command: (command_type(command), str(command.get("name"))))
    return hashlib.sha256(json.dumps(ordered, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def encode_marker(digest: str, synced_at: datetime.datetime, player_guilds: Sequence[int] = ()) -> bytes:
    """``player_guilds`` só entra se há algum: uma versão anterior lê o ``hash`` e ignora o resto."""
    marker = {"hash": digest, "synced_at": synced_at.isoformat(timespec="seconds")}
    return json.dumps({**marker, "player_guilds": list(player_guilds)} if player_guilds else marker).encode()


def decode_player_guilds(raw: bytes) -> tuple[int, ...]:
    """Os servidores em que o ``/player`` ficou; marca antiga (sem a lista) ou ilegível = nenhum."""
    try:
        marker = json.loads(raw)
    except ValueError, RecursionError:
        return ()
    guilds = marker.get("player_guilds") if isinstance(marker, dict) else None
    return tuple(guild for guild in guilds if type(guild) is int and guild > 0) if isinstance(guilds, list) else ()


def has_player(commands: Iterable[ApplicationCommand]) -> bool:
    return any(command.name == PLAYER_COMMAND for command in commands)


def only_player(commands: Sequence[ApplicationCommand]) -> bool:
    return len(commands) == 1 and has_player(commands)


def decode_marker(raw: bytes) -> str | None:
    """O hash da última sincronização conferida. Lê também o formato antigo (a lista dos comandos); ilegível = ``None``."""
    try:
        marker = json.loads(raw)
        if isinstance(marker, list) and all(isinstance(command, dict) for command in marker):
            return commands_hash(marker)
    except ValueError, TypeError, RecursionError:  # não é JSON, tipos misturados ou aninhado demais
        return None
    digest = marker.get("hash") if isinstance(marker, dict) else None
    return digest if isinstance(digest, str) else None


def describe_failure(error: Exception) -> str:
    """Motivo curto, sem o corpo da resposta."""
    if isinstance(error, SyncError):
        return str(error)[:MAX_FAILURE_CHARS]
    if isinstance(error, disnake.HTTPException):
        code = error.code if type(error.code) is int else "inválido"
        return f"o Discord respondeu HTTP {error.status}, código {code}"
    return f"erro inesperado: {type(error).__name__}"


def summarize_failures(failures: Sequence[str]) -> str:
    """Uma falha por linha para a resposta ao dono, com teto."""
    rest = len(failures) - MAX_LISTED
    return "\n".join([*failures[:MAX_LISTED], *([f"e mais {rest}"] if rest > 0 else [])])


# ---------------------------------------------------------------------- Discord e arquivo de marca


def marker_path(bot: BotCore) -> Path:
    return paths.RUNTIME_DIR / ".app_commands_sync_data" / f"{bot.user.id}.json"


async def _marked_cleared(bot: BotCore) -> bool:
    try:
        raw = await asyncio.to_thread(marker_path(bot).read_bytes)
    except FileNotFoundError:
        return False
    return decode_marker(raw) == commands_hash([])


async def already_cleared(bot: BotCore) -> bool:
    """A marca diz que esta aplicação já ficou sem comandos nossos; ilegível = não sabemos, então limpa de novo."""
    try:
        return await _marked_cleared(bot)
    except OSError:
        return False


async def _player_guilds(bot: BotCore) -> tuple[int, ...]:
    try:
        return decode_player_guilds(await asyncio.to_thread(marker_path(bot).read_bytes))
    except OSError:  # sem marca, ou ilegível: para quem publica, o ``_forget_cleared`` para tudo a seguir
        return ()


async def _forget_cleared(bot: BotCore) -> None:
    """Apaga a marca de "limpa" antes de publicar: se a sincronização falhar no meio e o bot virar reserva, ele limpa de novo."""
    try:
        if await _marked_cleared(bot):
            await asyncio.to_thread(marker_path(bot).unlink)
    except OSError as error:
        raise SyncError(f"a marca antiga não pôde ser apagada ({type(error).__name__}); nada foi enviado") from error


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
        _listed([plain_snippet(name, MAX_NAME_CHARS) for name in changed]),
    )


def _has_code(error: Exception, *codes: int) -> bool:
    return isinstance(error, disnake.HTTPException) and error.code in codes


async def _remove_player(bot: BotCore, guild_id: int) -> None:
    """Apaga só o ``/player`` do servidor. O bot já não está lá, ou o comando já saiu = pronto; outra falha sobe."""
    try:
        for command in check_list(await bot.http.get_guild_commands(bot.application_id, guild_id)):
            if command_type(command) == 1 and command.get("name") == PLAYER_COMMAND:
                await bot.http.delete_guild_command(bot.application_id, guild_id, command["id"])
                logger.info("Bot %s: /%s removido do servidor %s", bot.identifier, PLAYER_COMMAND, guild_id)
    except disnake.HTTPException as error:
        if not _has_code(error, MISSING_ACCESS, UNKNOWN_GUILD, UNKNOWN_COMMAND):
            raise


def _report(bot: BotCore, where: str, error: Exception) -> str:
    failure = f"{where}: {describe_failure(error)}"
    logger.error("Bot %s: %s não sincronizados", bot.identifier, failure, exc_info=error)
    return failure


async def sync_commands(bot: BotCore, scopes: Mapping[Scope, Sequence[ApplicationCommand]]) -> list[str]:
    """Deixa cada escopo só com os comandos dados (e o de entrada, se houver) e grava a marca se todos deram certo.

    Devolve os motivos das falhas. Com falha, a marca antiga fica (menos a de "limpa", que já não vale quando há o que publicar), o
    bot segue no ar e a próxima subida (ou o ``recarregar``) tenta de novo. A trava é a do próprio disnake: uma sincronização por vez e
    nunca junto com a leitura que ele faz ao conectar.

    O ``/player`` sai primeiro dos servidores que deixaram a lista. Se algum falhar, ele também não entra nos globais agora: apareceria
    duas vezes naquele servidor.
    """
    failures: list[str] = []
    player_guilds: list[int] = []
    async with bot._sync_queued:
        left = [guild for guild in await _player_guilds(bot) if guild not in scopes]
        if any(scopes.values()):
            try:
                await _forget_cleared(bot)
            except SyncError as error:
                logger.error("Bot %s: comandos não sincronizados: %s", bot.identifier, error, exc_info=error)
                return [describe_failure(error)]
        for guild in left:
            try:
                await _remove_player(bot, guild)
            except Exception as error:  # noqa: BLE001 - vira erro no log e aviso ao dono; o bot segue no ar
                failures.append(_report(bot, f"comandos do servidor {guild}", error))
        if failures and None in scopes:
            scopes = {**scopes, None: [command for command in scopes[None] if not has_player([command])]}
        for scope, desired in scopes.items():
            try:
                await _sync_scope(bot, scope, desired)
            except Exception as error:  # noqa: BLE001 - idem
                if only_player(desired) and _has_code(error, MISSING_ACCESS, UNKNOWN_GUILD):
                    # Um servidor da lista sem o bot não pode impedir a marca: ela é o que permite tirar o comando dos outros depois.
                    logger.warning("Bot %s: /%s fora do servidor %s: sem acesso", bot.identifier, PLAYER_COMMAND, scope)
                    continue
                where = "comandos globais" if scope is None else f"comandos do servidor {scope}"
                failures.append(_report(bot, where, error))
            else:
                if scope is not None and has_player(desired):
                    player_guilds.append(scope)
        if not failures:
            await _save_marker(bot, scopes, player_guilds)
    return failures


async def _save_marker(
    bot: BotCore, scopes: Mapping[Scope, Sequence[ApplicationCommand]], player_guilds: Sequence[int]
) -> None:
    sent = [dict(command.to_dict()) for desired in scopes.values() for command in desired]
    marker = encode_marker(commands_hash(sent), datetime.datetime.now(datetime.UTC), player_guilds)
    try:
        await asyncio.to_thread(write_private_atomic, marker_path(bot), marker)
    except OSError:
        logger.exception("Falha ao gravar os dados da sincronização dos comandos")
