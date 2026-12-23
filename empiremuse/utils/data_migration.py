"""Migração dos tokens cifrados (ADR-0009): uma passada idempotente, em lotes limitados, numa tarefa de fundo da subida.

Cifra o texto puro legado (só num banco legado, ``StorePlan.trust``) e recifra com a chave atual o que a chave antiga cifrou. Cada troca é
condicional ("só se o valor ainda é o lido"): nunca cria documento (um apagamento de dados no meio vence) e nunca desfaz uma gravação feita
no meio. Terminada sem teto, grava (ou recifra) a marca de migração; no banco em uso, o texto puro deixa de valer na hora. Só contagens no log.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Optional

from empiremuse.utils.data_cipher import DataCipher, DecryptFailed, is_encrypted
from empiremuse.utils.data_secrets import DONE, MIGRATING, StorePlan, read_marker, seal_marker
from empiremuse.utils.secret_fields import (
    USERS_SCOPE,
    YOUTUBE_SCOPE,
    SecretCodec,
    field_aad,
    get_path,
    secret_paths,
    with_path,
)
from empiremuse.utils.secret_store import SecretStore

logger = logging.getLogger(__name__)

MIGRATION_BATCH = 200  # documentos por consulta
MIGRATION_MAX_BATCHES = 5_000  # teto por subida (1 milhão de documentos com token); o que sobrar fica para a próxima
MIGRATION_PAUSE_S = 0.05  # entre lotes, para não monopolizar o banco nem o laço de eventos


@dataclass
class MigrationReport:
    encrypted: int = 0  # texto puro legado que foi cifrado
    rotated: int = 0  # cifrado com a chave antiga, recifrado com a atual
    unreadable: int = 0  # cifrado com chave desconhecida ou adulterado: fica como está (lido como ausente)
    untrusted: int = 0  # texto puro num banco que já não é legado: nunca é cifrado (lido como ausente)
    changed: int = 0  # mudou entre a leitura e a troca: quem gravou já cifrou
    batches: int = 0
    capped: bool = False  # parou no teto de lotes: o resto fica para a próxima subida


def _plain_for_migration(
    cipher: DataCipher, value: str, aad: bytes, trust_plaintext: bool, report: MigrationReport
) -> Optional[str]:
    """O texto puro a recifrar; ``None`` quando fica como está (cifrado que não decifra, ou texto puro que não vale)."""
    if not is_encrypted(value):
        if trust_plaintext:
            return value
        report.untrusted += 1
        return None
    try:
        return cipher.decrypt(value, aad)
    except DecryptFailed:
        report.unreadable += 1
        return None


async def _migrate_doc(
    store: SecretStore,
    cipher: DataCipher,
    scope: tuple[str, str],
    doc: dict,
    report: MigrationReport,
    trust_plaintext: bool,
) -> None:
    """Cifra o legado e recifra o da chave antiga num documento cru; cada campo de topo mudado é trocado só se ainda é o lido."""
    collection, db_name = scope
    id_ = str(doc.get("_id"))
    new_doc = doc
    kinds: dict[str, list[bool]] = {}  # campo de topo -> [era cifrado?] de cada valor trocado nele
    for path in secret_paths(collection, db_name, id_, doc):
        value = get_path(doc, path)
        if not isinstance(value, str) or not value or cipher.is_current(value):
            continue
        aad = field_aad(collection, db_name, id_, path)
        plain = _plain_for_migration(cipher, value, aad, trust_plaintext, report)
        if plain is None:
            continue
        new_doc = with_path(new_doc, path, cipher.encrypt(plain, aad))
        kinds.setdefault(path[0], []).append(is_encrypted(value))
    for top, was_encrypted in kinds.items():
        if not await store.replace_field_if_unchanged(scope, id_, top, doc[top], new_doc[top]):
            report.changed += len(was_encrypted)
            continue
        report.rotated += sum(was_encrypted)
        report.encrypted += len(was_encrypted) - sum(was_encrypted)


async def migrate(
    store: SecretStore,
    cipher: DataCipher,
    *,
    trust_plaintext: bool,
    batch_size: int = MIGRATION_BATCH,
    max_batches: int = MIGRATION_MAX_BATCHES,
    pause_s: float = MIGRATION_PAUSE_S,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> MigrationReport:
    """O documento do YouTube e depois ``global.users`` em páginas de ``batch_size`` por ordem de ``_id`` (nunca relê a mesma página)."""
    report = MigrationReport()
    if not cipher.available:
        return report
    if (youtube := await store.youtube_doc()) is not None:
        await _migrate_doc(store, cipher, YOUTUBE_SCOPE, youtube, report, trust_plaintext)
    after: Optional[str] = None
    while True:
        if report.batches >= max_batches:
            report.capped = True
            break
        docs = await store.user_page(after, batch_size, skip_kid=cipher.current_kid)
        if not docs:
            break
        report.batches += 1
        for doc in docs:
            await _migrate_doc(store, cipher, USERS_SCOPE, doc, report, trust_plaintext)
        if len(docs) < batch_size:
            break
        after = str(docs[-1].get("_id"))
        await sleep(pause_s)
    return report


async def _mark(store: SecretStore, cipher: DataCipher, phase: str) -> bool:
    """Grava a marca ``phase`` (ou a recifra com a chave atual, na troca de chave). Nunca sobre uma marca que esta chave não lê (ela
    pode ser da chave certa). ``False`` se não gravou: só o tipo vai ao log."""
    try:
        current = read_marker(cipher, await store.marker_doc())
        if current[0] == "invalid":
            logger.warning("Tokens cifrados: marca de migração ilegível com esta chave; não sobrescrita.")
            return False
        if current != (phase, True):
            await store.put_marker(seal_marker(cipher, phase))
    except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
        logger.error("Tokens cifrados: a marca de migração não foi gravada (%s).", type(exc).__name__)
        return False
    return True


def _log_report(report: MigrationReport) -> None:
    level = logging.WARNING if report.unreadable or report.untrusted or report.capped else logging.INFO
    logger.log(
        level,
        "Migração dos tokens cifrados: %d cifrado(s), %d recifrado(s) com a chave atual, %d ilegível(is), %d em texto puro "
        "recusado(s), %d mudado(s) no meio, %d lote(s)%s.",
        report.encrypted,
        report.rotated,
        report.unreadable,
        report.untrusted,
        report.changed,
        report.batches,
        "; parou no teto, o resto fica para a próxima subida" if report.capped else "",
    )


async def run_migration(plans: Sequence[StorePlan], codec: SecretCodec, **options: Any) -> None:
    """A tarefa da subida: roda uma vez em cada banco planejado e nunca derruba o bot (falha tenta de novo na próxima subida).
    ``options``: os de ``migrate`` (testes)."""
    for plan in plans:
        if plan.trust is None:
            logger.warning("Migração dos tokens cifrados adiada: a marca não pôde ser conferida nesta subida.")
            continue
        # Banco legado: a marca "migrando" já foi gravada pelo plano; aqui só é recifrada com a chave atual, se veio da antiga.
        if plan.trust and not await _mark(plan.store, codec.cipher, MIGRATING):
            continue
        try:
            report = await migrate(plan.store, codec.cipher, trust_plaintext=plan.trust, **options)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
            logger.error(
                "Migração dos tokens cifrados falhou (%s); tenta de novo na próxima subida.", type(exc).__name__
            )
            continue
        _log_report(report)
        if report.capped:
            continue
        await _mark(plan.store, codec.cipher, DONE)
        if plan.primary:
            codec.trust_plaintext = False
