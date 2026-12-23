"""Cifra dos tokens de terceiros guardados por pessoa (ADR-0009): AES-256-GCM, chave em ``EMPIREMUSE_DATA_KEY``.

Formato guardado: ``enc:v1:<kid>:<base64url(nonce de 12 bytes + texto cifrado + tag)>``. O ``kid`` são 8 hexadecimais do SHA-256 da
chave (com rótulo): diz qual chave cifrou, sem revelar nada dela. O dado associado (AAD) amarra o valor ao documento e ao campo, então
copiar o valor cifrado de uma pessoa para outra (ou de um campo para outro) faz a decifração falhar.

Valor sem o prefixo ``enc:`` é legado em texto puro: é lido como está e cifrado na próxima gravação (ou pela migração da subida).
Nenhuma função daqui registra no log o valor, o texto cifrado ou a chave.
"""

from __future__ import annotations

import base64
import hashlib
import os
from collections.abc import Callable, Mapping
from typing import Any, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_ENV = "EMPIREMUSE_DATA_KEY"
OLD_KEY_ENV = "EMPIREMUSE_DATA_KEY_OLD"  # só para decifrar, durante a troca de chave
ALLOW_UNREADABLE_ENV = "EMPIREMUSE_DATA_KEY_ALLOW_UNREADABLE"  # recuperação: sobe com valores ilegíveis, preservados
LEGACY_PLAINTEXT_ENV = "EMPIREMUSE_DATA_LEGACY_PLAINTEXT"  # "auto" (a marca decide) ou "off" (texto puro nunca vale)
LEGACY_PLAINTEXT_MODES = ("auto", "off")

ENCRYPTED_PREFIX = "enc:"
FORMAT_VERSION = "v1"
_V1_PREFIX = f"{ENCRYPTED_PREFIX}{FORMAT_VERSION}:"
KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
KID_HEX = 8
_KID_LABEL = b"empiremuse-data-key-id/v1\0"
_AAD_LABEL = "empiremuse/v1"


class InvalidDataKey(ValueError):
    """A chave configurada não é base64 de exatamente 32 bytes. A mensagem diz qual variável, nunca o valor."""


class DataKeyMissing(RuntimeError):
    """Pediram para guardar um token sem ``EMPIREMUSE_DATA_KEY``: nada é gravado (texto puro nunca mais vai ao banco)."""


class DecryptFailed(Exception):
    """O valor cifrado não pôde ser lido. ``reason`` é só o motivo (sem dado): ``unknown_key``, ``tampered`` ou ``malformed``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def parse_key(name: str, text: object) -> Optional[bytes]:
    """A chave de ``name`` (base64 padrão ou url-safe de 32 bytes); vazio ou ausente é ``None``. Erro nunca cita o valor."""
    if text is None:
        return None
    if not isinstance(text, str):
        raise InvalidDataKey(f"{name} precisa ser texto em base64.")
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        raw = base64.b64decode(cleaned.replace("-", "+").replace("_", "/"), validate=True)
    except ValueError:  # binascii.Error e o UnicodeEncodeError de um caractere fora do ASCII
        raise InvalidDataKey(f"{name} não é base64 válido.") from None
    if len(raw) != KEY_BYTES:
        raise InvalidDataKey(f"{name} precisa ter {KEY_BYTES} bytes (tem {len(raw)}).")
    return raw


def key_id(key: bytes) -> str:
    return hashlib.sha256(_KID_LABEL + key).hexdigest()[:KID_HEX]


def is_encrypted(value: object) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


def associated_data(scope: str, doc_id: object, field: str) -> bytes:
    return f"{_AAD_LABEL}\0{scope}\0{doc_id}\0{field}".encode()


class DataCipher:
    """``current``: a chave que cifra (``None`` = sem chave). ``old``: a anterior, só para decifrar durante a troca."""

    def __init__(
        self,
        current: Optional[bytes],
        old: Optional[bytes] = None,
        *,
        random_bytes: Callable[[int], bytes] = os.urandom,
    ) -> None:
        if old is not None and current is None:
            raise InvalidDataKey(f"{OLD_KEY_ENV} só vale junto com {KEY_ENV}.")
        self._random_bytes = random_bytes
        self._current = (key_id(current), AESGCM(current)) if current is not None else None
        self._keys: dict[str, AESGCM] = {}
        for key in (old, current):  # a atual por último: se as duas forem iguais, vale a atual
            if key is not None:
                self._keys[key_id(key)] = AESGCM(key)

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> DataCipher:
        """Lê as duas variáveis da configuração carregada (``config_loader``). ``InvalidDataKey`` para chave mal formada."""
        return cls(parse_key(KEY_ENV, config.get(KEY_ENV)), parse_key(OLD_KEY_ENV, config.get(OLD_KEY_ENV)))

    @property
    def available(self) -> bool:
        return self._current is not None

    @property
    def known_kids(self) -> tuple[str, ...]:
        """Os ``kid`` que este processo decifra (a atual e a antiga)."""
        return tuple(self._keys)

    @property
    def current_kid(self) -> Optional[str]:
        return self._current[0] if self._current is not None else None

    @property
    def has_old_key(self) -> bool:
        return len(self._keys) > 1

    def is_current(self, value: object) -> bool:
        """Já está cifrado com a chave atual (nada a migrar)?"""
        return (
            self._current is not None
            and isinstance(value, str)
            and value.startswith(f"{_V1_PREFIX}{self._current[0]}:")
        )

    def encrypt(self, plaintext: str, aad: bytes) -> str:
        if self._current is None:
            raise DataKeyMissing(f"{KEY_ENV} não configurada.")
        kid, aead = self._current
        nonce = self._random_bytes(NONCE_BYTES)
        sealed = aead.encrypt(nonce, plaintext.encode("utf-8"), aad)
        return f"{_V1_PREFIX}{kid}:{base64.urlsafe_b64encode(nonce + sealed).decode('ascii')}"

    def decrypt(self, stored: str, aad: bytes) -> str:
        """O texto puro de ``stored`` (que tem o prefixo ``enc:``). ``DecryptFailed`` com o motivo quando não dá."""
        if not stored.startswith(_V1_PREFIX):
            raise DecryptFailed("malformed")  # versão desconhecida: nunca é lida como texto puro
        kid, sep, body = stored[len(_V1_PREFIX) :].partition(":")
        if not sep or len(kid) != KID_HEX:
            raise DecryptFailed("malformed")
        aead = self._keys.get(kid)
        if aead is None:
            raise DecryptFailed("unknown_key")
        try:
            blob = base64.urlsafe_b64decode(body.encode("ascii"))
        except ValueError:
            raise DecryptFailed("malformed") from None
        if len(blob) < NONCE_BYTES + TAG_BYTES:
            raise DecryptFailed("malformed")
        try:
            plain = aead.decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], aad)
            return plain.decode("utf-8")
        except InvalidTag, UnicodeDecodeError:
            raise DecryptFailed("tampered") from None
