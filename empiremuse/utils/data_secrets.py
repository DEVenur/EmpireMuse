"""Subida dos tokens cifrados (ADR-0009): ``global.users`` e o refresh token do YouTube em ``global.global``.

``boot_check``: decide se o bot pode subir.
- Sem chave: só sem nenhum token guardado (instalação nova); com qualquer token (cifrado ou legado) ou sem resposta do banco, não sobe.
- Com chave: não sobe se algum valor foi cifrado por uma chave que este processo não tem, ou se uma amostra do que ele deveria ler não
  decifra (chave trocada por engano, adulteração). ``EMPIREMUSE_DATA_KEY_ALLOW_UNREADABLE`` (recuperação do operador) deixa subir com um
  ERROR que conta os valores por campo; eles ficam preservados e valem como ausentes. Sem resposta do banco sobe com um aviso: a gravação
  nunca destrói o que não lê.

``plan_store``: decide se o texto puro de um banco ainda é legado legítimo. A marca (``global.global``, id ``data_secrets_migrated``) é
um AES-GCM de um rótulo fixo ("migrando" ou "migrado") com AAD do próprio id: só quem tem a chave a forja. É legado o banco com a marca
"migrando" válida (uma migração que parou no teto ou caiu) ou SEM marca e SEM nenhum valor cifrado. Com a marca "migrado", uma marca
inválida, ou sem marca e com valor cifrado, texto puro num campo de token nunca vale, de uma subida para outra.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Optional

from empiremuse.utils.data_cipher import (
    ALLOW_UNREADABLE_ENV,
    KEY_ENV,
    DataCipher,
    DecryptFailed,
    associated_data,
    is_encrypted,
)
from empiremuse.utils.secret_fields import (
    USERS_SCOPE,
    YOUTUBE_MAP,
    YOUTUBE_SCOPE,
    field_aad,
    get_path,
    secret_paths,
)
from empiremuse.utils.secret_store import MARKER_DOC_ID as MARKER_ID
from empiremuse.utils.secret_store import SecretStore

logger = logging.getLogger(__name__)

BOOT_SAMPLE = 5  # documentos cifrados com uma chave conhecida que a subida tenta decifrar
MARKER_FIELD = "proof"
MIGRATING, DONE = "migrating", "done"
_MARKER_LABELS = {MIGRATING: "empiremuse/data-secrets/migrating/v1", DONE: "empiremuse/data-secrets/migrated/v1"}

BootStatus = Literal["ok", "warn", "fail"]
MarkerPhase = Literal["absent", "invalid", "migrating", "done"]


@dataclass(frozen=True)
class BootDecision:
    start: bool
    status: BootStatus
    detail: str


@dataclass(frozen=True)
class StorePlan:
    """``trust``: ``True`` = banco legado (a migração cifra o texto puro); ``False`` = texto puro nunca vale; ``None`` = não deu para
    saber (o banco não respondeu): a migração não roda nesta subida e o texto puro não vale."""

    store: SecretStore
    trust: Optional[bool]
    primary: bool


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


def _label(path: tuple[str, ...]) -> str:
    return YOUTUBE_MAP if path[0] == YOUTUBE_MAP else ".".join(path)


# --- marca de migração ---------------------------------------------------------------------------------------------------------------


def _marker_aad() -> bytes:
    return associated_data(".".join(YOUTUBE_SCOPE), MARKER_ID, MARKER_FIELD)


def seal_marker(cipher: DataCipher, phase: str) -> dict[str, Any]:
    return {MARKER_FIELD: cipher.encrypt(_MARKER_LABELS[phase], _marker_aad())}


def read_marker(cipher: DataCipher, doc: Optional[dict]) -> tuple[MarkerPhase, bool]:
    """A fase da marca e se ela já está na chave atual. Sem a prova certa (forjada, outra chave, adulterada), ``invalid``."""
    if doc is None:
        return "absent", False
    proof = doc.get(MARKER_FIELD)
    if not isinstance(proof, str) or not is_encrypted(proof):
        return "invalid", False
    try:
        label = cipher.decrypt(proof, _marker_aad())
    except DecryptFailed:
        return "invalid", False
    phase: MarkerPhase = (
        "migrating" if label == _MARKER_LABELS[MIGRATING] else "done" if label == _MARKER_LABELS[DONE] else "invalid"
    )
    return phase, cipher.is_current(proof)


async def _has_ciphertext(store: SecretStore) -> bool:
    if await store.users_matching("^enc:", 1):
        return True
    return any(is_encrypted(value) for _, _, value in _values(YOUTUBE_SCOPE, await store.youtube_doc()))


async def plan_store(
    store: SecretStore, cipher: DataCipher, *, primary: bool, legacy_plaintext: str = "auto"
) -> StorePlan:
    """``legacy_plaintext="off"`` (``EMPIREMUSE_DATA_LEGACY_PLAINTEXT``): texto puro nunca vale, diga a marca o que disser. Com ``"auto"``,
    quem escreve no banco ainda pode repor uma marca "migrando" antiga, ou apagar a marca quando não há nada cifrado: risco residual."""
    try:
        phase, _current = read_marker(cipher, await store.marker_doc())
        if phase == "invalid":
            # Chave errada, recuperação ligada ou ``_OLD`` retirada antes de recifrá-la: regravar a marca com esta chave prenderia o
            # legado restante. Nada é confiado e a passada não roda até a chave certa voltar.
            logger.warning(
                "Tokens cifrados: marca de migração inválida ou ilegível com esta chave; migração não roda nesta subida."
            )
            return StorePlan(store, None, primary)
        if legacy_plaintext == "off":
            return StorePlan(store, False, primary)
        if phase != "absent":
            return StorePlan(store, phase == "migrating", primary)
        if await _has_ciphertext(store):
            return StorePlan(store, False, primary)
        # Legado: a marca "migrando" vai ao banco antes de o bot gravar o primeiro token cifrado; sem ela, uma queda logo depois
        # deixaria o banco "sem marca e com cifrado" e o resto do legado deixaria de valer na subida seguinte.
        await store.put_marker(seal_marker(cipher, MIGRATING))
        return StorePlan(store, True, primary)
    except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
        logger.warning(
            "Tokens cifrados: a marca de migração não pôde ser lida (%s); texto puro não vale.", type(exc).__name__
        )
        return StorePlan(store, None, primary)


# --- subida --------------------------------------------------------------------------------------------------------------------------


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


async def unreadable_counts(store: SecretStore, cipher: DataCipher) -> Counter[str]:
    """Quantos valores este processo não lê, por campo e motivo (``"token (chave desconhecida)"``); nunca o valor."""
    kids = "|".join(re.escape(kid) for kid in cipher.known_kids)
    unknown, known = re.compile(f"^enc:(?!v1:(?:{kids}):)"), re.compile(f"^enc:v1:(?:{kids}):")
    counts: Counter[str] = Counter()
    if await store.users_matching(
        unknown.pattern, 1
    ):  # a contagem varre a coleção: só quando já se sabe que há o que contar
        for field, count in (await store.count_matching(unknown.pattern)).items():
            counts[f"{field} (chave desconhecida)"] += count
    youtube = _values(YOUTUBE_SCOPE, await store.youtube_doc())
    counts[f"{YOUTUBE_MAP} (chave desconhecida)"] += sum(1 for _, _, value in youtube if unknown.match(value))
    sample = [
        (USERS_SCOPE, v)
        for doc in await store.users_matching(known.pattern, BOOT_SAMPLE)
        for v in _values(USERS_SCOPE, doc)
    ]
    for scope, (id_, path, value) in sample + [(YOUTUBE_SCOPE, v) for v in youtube]:
        if not known.match(value):
            continue
        try:
            cipher.decrypt(value, field_aad(*scope, id_, path))
        except DecryptFailed:
            counts[f"{_label(path)} (não confere, na amostra)"] += 1
    return +counts  # só os positivos


def _describe(counts: Counter[str]) -> str:
    return ", ".join(f"{field}: {count}" for field, count in sorted(counts.items()))


async def _boot_with_key(store: SecretStore, cipher: DataCipher, allow_unreadable: bool) -> BootDecision:
    counts = await unreadable_counts(store, cipher)
    old = " e a chave antiga (só leitura)" if cipher.has_old_key else ""
    if not counts:
        return BootDecision(
            True, "ok", f"tokens cifrados com AES-256-GCM; chave atual{old} carregada e conferida no banco"
        )
    if allow_unreadable:
        return BootDecision(
            True,
            "fail",
            f"{ALLOW_UNREADABLE_ENV} ligada: subindo com tokens que nenhuma chave lê ({_describe(counts)}); eles ficam no banco como "
            "estão e valem como ausentes (recuperação na ADR-0009)",
        )
    return BootDecision(
        False,
        "fail",
        f"tokens que esta chave não lê ({_describe(counts)}): configure a chave certa (ou a antiga em {KEY_ENV}_OLD); para subir "
        f"assim mesmo, preservando-os, {ALLOW_UNREADABLE_ENV}=1 (recuperação na ADR-0009). Nada foi alterado",
    )


async def boot_check(store: SecretStore, cipher: DataCipher, *, allow_unreadable: bool = False) -> BootDecision:
    if not cipher.available:
        return await _boot_without_key(store)
    try:
        return await _boot_with_key(store, cipher, allow_unreadable)
    except Exception as exc:  # noqa: BLE001 - só o tipo vai ao log
        return BootDecision(
            True,
            "warn",
            f"chave carregada, mas o banco não respondeu à conferência ({type(exc).__name__}); nada é apagado ao gravar",
        )


def plans_trust(plans: Sequence[StorePlan]) -> bool:
    """O ``trust_plaintext`` inicial do codec: o do banco em uso (o primeiro plano)."""
    return any(plan.primary and plan.trust is True for plan in plans)
