"""Subida e migração dos tokens cifrados (ADR-0009): ``global.users`` e o refresh token do YouTube em ``global.global``.

``boot_check``: decide se o bot pode subir. Com chave, sim. Sem chave, só se o banco não tem nenhum token cifrado (senão todos os vínculos
se perderiam em silêncio) e com um ERROR no log; se o banco não responde, não dá para saber e a subida para.

``migrate``: uma passada idempotente, em lotes limitados, que cifra o texto puro legado e recifra com a chave atual o que a chave antiga
cifrou. Cada troca é condicional ("só se o valor ainda é o lido"): nunca cria documento (um apagamento de dados no meio vence) e nunca
desfaz uma gravação feita no meio. O log leva só contagens.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Optional, Protocol

from empiremuse.utils.data_cipher import KEY_ENV, DataCipher, DecryptFailed, is_encrypted
from empiremuse.utils.secret_fields import (
    USERS_SCOPE,
    YOUTUBE_DOC_ID,
    YOUTUBE_SCOPE,
    field_aad,
    get_path,
    secret_paths,
    with_path,
)

logger = logging.getLogger(__name__)

MIGRATION_BATCH = 200  # documentos por consulta
MIGRATION_MAX_BATCHES = 5_000  # teto por subida (1 milhão de documentos com token); o que sobrar fica para a próxima
MIGRATION_PAUSE_S = 0.05  # entre lotes, para não monopolizar o banco nem o laço de eventos

BootStatus = Literal["ok", "warn", "fail"]


class SecretStore(Protocol):
    async def raw_user_secret_page(self, after_id: Optional[str], limit: int) -> list[dict]: ...

    async def raw_doc(self, collection: str, db_name: str, id_: str) -> Optional[dict]: ...

    async def replace_field_if_unchanged(
        self, collection: str, db_name: str, id_: str, field: str, old: Any, new: Any
    ) -> bool: ...

    async def has_encrypted_secrets(self) -> bool: ...


@dataclass(frozen=True)
class BootDecision:
    start: bool
    status: BootStatus
    detail: str


async def boot_check(store: SecretStore, cipher: DataCipher) -> BootDecision:
    if cipher.available:
        old = " e a chave antiga (só leitura)" if cipher.has_old_key else ""
        return BootDecision(True, "ok", f"tokens cifrados com AES-256-GCM; chave atual{old} carregada")
    try:
        found = await store.has_encrypted_secrets()
    except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
        return BootDecision(
            False,
            "fail",
            f"{KEY_ENV} ausente e o banco não respondeu ({type(exc).__name__}): não dá para saber se há tokens cifrados",
        )
    if found:
        return BootDecision(
            False,
            "fail",
            f"o banco tem tokens cifrados e {KEY_ENV} não está configurada: configure a mesma chave e suba de novo",
        )
    return BootDecision(
        True,
        "fail",
        f"{KEY_ENV} não configurada: Last.fm, o token do RPC e o refresh token do YouTube ficam desligados (nenhum token é lido "
        "nem guardado) até a chave existir",
    )


@dataclass
class MigrationReport:
    encrypted: int = 0  # texto puro legado que foi cifrado
    rotated: int = 0  # cifrado com a chave antiga, recifrado com a atual
    unreadable: int = 0  # cifrado com chave desconhecida ou adulterado: fica como está (lido como ausente)
    changed: int = 0  # mudou entre a leitura e a troca: quem gravou já cifrou
    batches: int = 0
    capped: bool = False  # parou no teto de lotes: o resto fica para a próxima subida


def _plain_for_migration(cipher: DataCipher, value: str, aad: bytes, report: MigrationReport) -> Optional[str]:
    """O texto puro a recifrar; ``None`` (contado como ilegível) se é cifrado e não decifra: fica como está."""
    if not is_encrypted(value):
        return value
    try:
        return cipher.decrypt(value, aad)
    except DecryptFailed:
        report.unreadable += 1
        return None


async def _migrate_doc(
    store: SecretStore, cipher: DataCipher, scope: tuple[str, str], doc: dict, report: MigrationReport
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
        plain = _plain_for_migration(cipher, value, aad, report)
        if plain is None:
            continue
        new_doc = with_path(new_doc, path, cipher.encrypt(plain, aad))
        kinds.setdefault(path[0], []).append(is_encrypted(value))
    for top, was_encrypted in kinds.items():
        if not await store.replace_field_if_unchanged(collection, db_name, id_, top, doc[top], new_doc[top]):
            report.changed += len(was_encrypted)
            continue
        report.rotated += sum(was_encrypted)
        report.encrypted += len(was_encrypted) - sum(was_encrypted)


async def migrate(
    store: SecretStore,
    cipher: DataCipher,
    *,
    batch_size: int = MIGRATION_BATCH,
    max_batches: int = MIGRATION_MAX_BATCHES,
    pause_s: float = MIGRATION_PAUSE_S,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> MigrationReport:
    """Cifra o legado e recifra o da chave antiga: o documento do YouTube e depois ``global.users`` em páginas de ``batch_size`` por
    ordem de ``_id`` (nunca relê a mesma página)."""
    report = MigrationReport()
    if not cipher.available:
        return report
    if (youtube := await store.raw_doc(*YOUTUBE_SCOPE, YOUTUBE_DOC_ID)) is not None:
        await _migrate_doc(store, cipher, YOUTUBE_SCOPE, youtube, report)
    after: Optional[str] = None
    while True:
        if report.batches >= max_batches:
            report.capped = True
            break
        docs = await store.raw_user_secret_page(after, batch_size)
        if not docs:
            break
        report.batches += 1
        for doc in docs:
            await _migrate_doc(store, cipher, USERS_SCOPE, doc, report)
        if len(docs) < batch_size:
            break
        after = str(docs[-1].get("_id"))
        await sleep(pause_s)
    return report


async def run_migration(store: SecretStore, cipher: DataCipher) -> None:
    """A tarefa da subida: roda uma vez, loga só contagens e nunca derruba o bot (falha tenta de novo na próxima subida)."""
    try:
        report = await migrate(store, cipher)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
        logger.error("Migração dos tokens cifrados falhou (%s); tenta de novo na próxima subida.", type(exc).__name__)
        return
    level = logging.WARNING if report.unreadable or report.capped else logging.INFO
    logger.log(
        level,
        "Migração dos tokens cifrados: %d cifrado(s), %d recifrado(s) com a chave atual, %d ilegível(is), %d mudado(s) no meio, "
        "%d lote(s)%s.",
        report.encrypted,
        report.rotated,
        report.unreadable,
        report.changed,
        report.batches,
        "; parou no teto, o resto fica para a próxima subida" if report.capped else "",
    )
