"""Os tokens de terceiros guardados no banco (ADR-0009): o banco só vê o valor cifrado, o resto do código só vê o texto puro.

``SecretCodec`` fica no banco (``utils/db.py``): ``open_doc`` decifra o que é lido e ``seal_doc`` cifra uma CÓPIA do que é gravado (o
cache e quem chamou continuam com o texto puro). Campos cifrados:
- ``global.users``: ``token`` (o token do RPC) e ``lastfm.sessionkey`` (a sessão do Last.fm), de cada pessoa;
- ``global.global``, documento ``youtube_data``: cada valor de ``refresh_tokens`` (o refresh token do YouTube de cada conta Google).

Regras:
- Valor que não decifra (chave desconhecida, adulterado, mal formado) vira ``""``: a pessoa liga de novo. O log conta, nunca mostra dado.
- Sem chave: todo token lido vale ``""`` e gravar um token não vazio levanta ``DataKeyMissing`` (texto puro nunca mais vai ao banco).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from empiremuse.utils.data_cipher import DataCipher, DataKeyMissing, DecryptFailed, associated_data, is_encrypted

logger = logging.getLogger(__name__)

Path = tuple[str, ...]

# (banco, coleção) no vocabulário de ``utils/db.py``: ``collection``, ``db_name``
USERS_SCOPE = ("global", "users")
USER_SECRET_FIELDS: tuple[Path, ...] = (("token",), ("lastfm", "sessionkey"))
USER_SECRET_TOPS = tuple(dict.fromkeys(path[0] for path in USER_SECRET_FIELDS))  # os campos de topo que guardam token
YOUTUBE_SCOPE = ("global", "global")
YOUTUBE_DOC_ID = "youtube_data"
YOUTUBE_MAP = "refresh_tokens"  # {e-mail da conta: refresh token}


def get_path(doc: Mapping[str, Any], path: Path) -> Any:
    node: Any = doc
    for part in path:
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return node


def with_path(doc: Mapping[str, Any], path: Path, value: Any) -> dict[str, Any]:
    """Cópia de ``doc`` com ``value`` em ``path``; só os dicionários do caminho são copiados (o resto é compartilhado)."""
    head, *rest = path
    copy = dict(doc)
    if not rest:
        copy[head] = value
        return copy
    child = doc.get(head)
    copy[head] = with_path(child if isinstance(child, Mapping) else {}, tuple(rest), value)
    return copy


def applies(collection: str, db_name: str) -> bool:
    return (collection, db_name) in (USERS_SCOPE, YOUTUBE_SCOPE)


def secret_paths(collection: str, db_name: str, doc_id: object, doc: Mapping[str, Any]) -> tuple[Path, ...]:
    """Os caminhos com token deste documento (vazio se a coleção ou o documento não guardam token)."""
    if (collection, db_name) == USERS_SCOPE:
        return USER_SECRET_FIELDS
    if (collection, db_name) == YOUTUBE_SCOPE and str(doc_id) == YOUTUBE_DOC_ID:
        tokens = doc.get(YOUTUBE_MAP)
        return tuple((YOUTUBE_MAP, str(account)) for account in tokens) if isinstance(tokens, Mapping) else ()
    return ()


def field_aad(collection: str, db_name: str, doc_id: object, path: Path) -> bytes:
    # As partes do caminho vão separadas por \0: um e-mail com ponto não se confunde com um caminho mais fundo.
    return associated_data(f"{collection}.{db_name}", doc_id, "\0".join(path))


def _label(path: Path) -> str:
    """O nome do campo para o log: nunca a chave do mapa (o e-mail da conta do YouTube)."""
    return path[0] if path[0] == YOUTUBE_MAP else ".".join(path)


class SecretCodec:
    def __init__(self, cipher: DataCipher) -> None:
        self.cipher = cipher

    applies = staticmethod(applies)

    def open_value(self, collection: str, db_name: str, doc_id: object, path: Path, value: Any) -> Any:
        """O texto puro de um valor guardado; ``""`` quando não decifra ou quando não há chave."""
        if not isinstance(value, str) or not value:
            return value
        if not self.cipher.available:
            return ""
        if not is_encrypted(value):
            return value  # legado em texto puro: vale até ser regravado (cifrado)
        try:
            return self.cipher.decrypt(value, field_aad(collection, db_name, doc_id, path))
        except DecryptFailed as error:
            logger.warning(
                "Token guardado não decifrado (campo %s, motivo %s): tratado como ausente; é preciso ligar de novo.",
                _label(path),
                error.reason,
            )
            return ""

    def open_doc(self, doc: Mapping[str, Any], doc_id: object, collection: str, db_name: str) -> dict[str, Any]:
        opened = dict(doc)
        for path in secret_paths(collection, db_name, doc_id, doc):
            value = get_path(opened, path)
            plain = self.open_value(collection, db_name, doc_id, path, value)
            if plain is not value:
                opened = with_path(opened, path, plain)
        return opened

    def seal_value(self, collection: str, db_name: str, doc_id: object, path: Path, value: Any) -> Any:
        """O valor que vai ao banco. Sem chave, token não vazio levanta ``DataKeyMissing``."""
        if not isinstance(value, str) or not value:
            return value
        if is_encrypted(value):
            # Só chega aqui se alguém passou adiante o valor cifrado cru (a leitura já decifra): é recifrado com a chave atual e
            # para ESTE documento e campo, ou vira "" se não decifra. Nunca é copiado como veio.
            value = self.open_value(collection, db_name, doc_id, path, value)
            if not value:
                return ""
        if not self.cipher.available:
            logger.error(
                "Token não guardado (campo %s): EMPIREMUSE_DATA_KEY não configurada; texto puro nunca vai ao banco.",
                _label(path),
            )
            raise DataKeyMissing("EMPIREMUSE_DATA_KEY não configurada")
        return self.cipher.encrypt(value, field_aad(collection, db_name, doc_id, path))

    def seal_doc(self, doc: Mapping[str, Any], doc_id: object, collection: str, db_name: str) -> dict[str, Any]:
        """Cópia de ``doc`` com os tokens cifrados. Sem chave, token não vazio levanta ``DataKeyMissing`` e nada é gravado."""
        sealed = dict(doc)
        for path in secret_paths(collection, db_name, doc_id, doc):
            value = get_path(sealed, path)
            stored = self.seal_value(collection, db_name, doc_id, path, value)
            if stored is not value:
                sealed = with_path(sealed, path, stored)
        return sealed
