"""Subida e migração dos tokens cifrados (ADR-0009): ``global.users`` e o refresh token do YouTube em ``global.global``.

``boot_check``: decide se o bot pode subir.
- Sem chave: só sem nenhum token guardado (instalação nova); com qualquer token (cifrado ou legado) ou sem resposta do banco, não sobe.
- Com chave: não sobe se algum valor foi cifrado por uma chave que este processo não tem, ou se uma amostra do que ele deveria ler não
  decifra (chave trocada por engano, adulteração). Sem resposta do banco sobe com um aviso: a gravação nunca destrói o que não lê.

``migrate``: uma passada idempotente, em lotes limitados, que cifra o texto puro legado e recifra com a chave atual o que a chave antiga
cifrou. Cada troca é condicional ("só se o valor ainda é o lido"): nunca cria documento (um apagamento de dados no meio vence) e nunca
desfaz uma gravação feita no meio. O log leva só contagens. Terminada sem teto em todos os bancos, o texto puro deixa de valer.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Optional

from empiremuse.utils.data_cipher import KEY_ENV, DataCipher, DecryptFailed, is_encrypted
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
BOOT_SAMPLE = 5  # documentos cifrados com uma chave conhecida que a subida tenta decifrar

BootStatus = Literal["ok", "warn", "fail"]


@dataclass(frozen=True)
class BootDecision:
    start: bool
    status: BootStatus
    detail: str


def _values(scope: tuple[str, str], doc: Optional[dict]) -> list[tuple[str, tuple[str, ...], str]]:
    """``(_id, caminho, valor)`` dos tokens não vazios de um documento cru."""
    if not doc:
        return []
    id_ = str(doc.get("_id"))
    found = []
    for path in secret_paths(*scope, id_, doc):
        value = get_path(doc, path)
        if isinstance(value, str) and value:
            found.append((id_, path, value))
    return found


async def _boot_without_key(store: SecretStore) -> BootDecision:
    try:
        stored = bool(await store.user_page(None, 1, skip_kid=None)) or bool(
            _values(YOUTUBE_SCOPE, await store.youtube_doc())
        )
    except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
        return BootDecision(
            False,
            "fail",
            f"{KEY_ENV} ausente e o banco não respondeu ({type(exc).__name__}): não dá para saber se há tokens",
        )
    if stored:
        return BootDecision(
            False,
            "fail",
            f"o banco tem tokens guardados e {KEY_ENV} não está configurada: configure a chave (a mesma, se já cifrou) e suba de novo",
        )
    return BootDecision(
        True,
        "fail",
        f"{KEY_ENV} não configurada: Last.fm, o token do RPC e o refresh token do YouTube ficam desligados (nenhum token é "
        "guardado) até a chave existir",
    )


def _kids_pattern(kids: Sequence[str]) -> str:
    return "|".join(re.escape(kid) for kid in kids)


async def _boot_with_key(store: SecretStore, cipher: DataCipher) -> BootDecision:
    kids = _kids_pattern(cipher.known_kids)
    youtube = _values(YOUTUBE_SCOPE, await store.youtube_doc())
    unknown = re.compile(f"^enc:(?!v1:(?:{kids}):)")
    if await store.users_matching(unknown.pattern, 1) or any(unknown.match(value) for _, _, value in youtube):
        return BootDecision(
            False,
            "fail",
            f"o banco tem tokens cifrados com uma chave que não está em {KEY_ENV} nem na _OLD: configure a chave certa e suba de novo",
        )
    known = re.compile(f"^enc:v1:(?:{kids}):")
    sample = [
        (USERS_SCOPE, v)
        for doc in await store.users_matching(known.pattern, BOOT_SAMPLE)
        for v in _values(USERS_SCOPE, doc)
    ]
    sample += [(YOUTUBE_SCOPE, v) for v in youtube]
    for scope, (id_, path, value) in sample:
        if not known.match(value):
            continue
        try:
            cipher.decrypt(value, field_aad(*scope, id_, path))
        except DecryptFailed:
            return BootDecision(
                False,
                "fail",
                "um token cifrado do banco não confere com a chave (adulterado ou chave errada): nada foi alterado",
            )
    old = " e a chave antiga (só leitura)" if cipher.has_old_key else ""
    return BootDecision(True, "ok", f"tokens cifrados com AES-256-GCM; chave atual{old} carregada e conferida no banco")


async def boot_check(store: SecretStore, cipher: DataCipher) -> BootDecision:
    if not cipher.available:
        return await _boot_without_key(store)
    try:
        return await _boot_with_key(store, cipher)
    except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
        return BootDecision(
            True,
            "warn",
            f"chave carregada, mas o banco não respondeu à conferência ({type(exc).__name__}); nada é apagado ao gravar",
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
        if not await store.replace_field_if_unchanged(scope, id_, top, doc[top], new_doc[top]):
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
    if (youtube := await store.youtube_doc()) is not None:
        await _migrate_doc(store, cipher, YOUTUBE_SCOPE, youtube, report)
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
            await _migrate_doc(store, cipher, USERS_SCOPE, doc, report)
        if len(docs) < batch_size:
            break
        after = str(docs[-1].get("_id"))
        await sleep(pause_s)
    return report


async def run_migration(stores: Iterable[SecretStore], codec: SecretCodec, **options: Any) -> None:
    """A tarefa da subida: roda uma vez em cada banco, loga só contagens e nunca derruba o bot (falha tenta de novo na próxima subida).
    Só quando todos terminam sem teto o codec deixa de confiar em texto puro (``trust_plaintext``)."""
    complete = True
    for store in stores:
        try:
            report = await migrate(store, codec.cipher, **options)  # ``options``: os de ``migrate`` (testes)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
            logger.error(
                "Migração dos tokens cifrados falhou (%s); tenta de novo na próxima subida.", type(exc).__name__
            )
            complete = False
            continue
        complete = complete and not report.capped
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
    if complete:
        codec.trust_plaintext = False
