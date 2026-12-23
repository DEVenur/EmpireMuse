"""Os tokens de terceiros guardados no banco (ADR-0009): o banco só vê o valor cifrado, o resto do código só vê o texto puro.

``SecretCodec`` fica no banco (``utils/db.py``): ``open_doc`` decifra o que é lido e ``seal_doc`` cifra uma CÓPIA do que é gravado (o
cache e quem chamou continuam com o texto puro). Campos cifrados:
- ``global.users``: ``token`` (o token do RPC) e ``lastfm.sessionkey`` (a sessão do Last.fm), de cada pessoa;
- ``global.global``, documento ``youtube_data``: cada valor de ``refresh_tokens`` (o refresh token do YouTube de cada conta Google).

Regras:
- Valor que não decifra (chave desconhecida, adulterado, mal formado) vale ``""`` para o código, mas é ``UnreadableSecret``: a próxima
  gravação o devolve ao banco como estava (só um token novo ou um ``""`` explícito o substituem). O log conta, nunca mostra dado.
- Sem chave: todo token lido é ilegível (vale ``""``) e gravar um token novo levanta ``DataKeyMissing`` (texto puro nunca vai ao banco).
- Texto puro num campo de token só vale num banco legado (sem marca de migração e sem nada cifrado, ``utils/data_secrets.py``); fora
  dele é ilegível (vale ``""``, nunca é cifrado; ``trust_plaintext``), de uma subida para outra.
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
# ATENÇÃO: um token ilegível chega ao código como ``UnreadableSecret`` (vale ``""``). Qualquer operação de ``str`` sobre ele antes de
# gravar de volta (``strip``, f-string, ``json`` ida e volta, ``str(v)``, ``v or ""``) devolve um ``""`` comum, e a gravação seguinte
# apaga o token que outra chave lê. Copie o valor como está (``deepcopy``/``dict`` preservam) ou troque-o de propósito.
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


def log_label(path: Path) -> str:
    """O nome do campo para o log, sempre um literal fixo: nada do caminho (a chave do mapa do YouTube é o e-mail da conta) vai ao log."""
    if path[0] == YOUTUBE_MAP:
        return "refresh_tokens"
    if path == ("token",):
        return "token"
    if path == ("lastfm", "sessionkey"):
        return "lastfm.sessionkey"
    return "outro campo"


class UnreadableSecret(str):
    """Um token guardado que este processo não consegue ler (sem chave, chave desconhecida, adulterado, texto puro fora de
    um banco legado).

    Para o código vale ``""`` (é uma ``str`` vazia: falsa e igual a ``""``), mas carrega o valor cru: a próxima gravação do documento o
    devolve ao banco como estava, para uma gravação sem relação (``last_tracks``, prefixo) nunca destruir um token que outra chave lê.
    Trocar o campo por um token novo ou por ``""`` explícito (desligar, apagar dados) substitui o valor. O ``repr`` não mostra o cru.

    ATENÇÃO: toda operação de ``str`` (``strip``, concatenação, f-string, ``str(v)``, ``v or ""``, ``json.dumps``/``loads``) devolve uma
    ``str`` comum, sem o ``raw``: se esse resultado for gravado, o token some (é o caminho de perda que esta classe fecha). Passe adiante o
    próprio objeto; ``copy``/``deepcopy``/``pickle`` o preservam (``__reduce__``).
    """

    raw: str

    def __new__(cls, raw: str) -> UnreadableSecret:
        obj = super().__new__(cls, "")
        obj.raw = raw
        return obj

    def __reduce__(
        self,
    ) -> tuple[type[UnreadableSecret], tuple[str]]:  # ``deepcopy`` (``change_user_doc``, painel) preserva
        return (UnreadableSecret, (self.raw,))


def unreadable_paths(doc: Mapping[str, Any]) -> list[str]:
    """Os campos de token (caminho com ponto) de um documento aberto de ``global.users`` que este processo não lê."""
    return [".".join(path) for path in USER_SECRET_FIELDS if isinstance(get_path(doc, path), UnreadableSecret)]


class SecretCodec:
    """``trust_plaintext``: texto puro vale só num banco legado, até a migração terminar. A subida o decide pela marca de migração
    persistida (``data_secrets.plan_store``) antes de qualquer leitura; fora disso, texto puro num campo de token é tratado como ausente
    (pode ter sido plantado por quem escreve no banco): vale ``""``, nunca é cifrado e fica no banco como está (``UnreadableSecret``).
    Começa ``False``: sem a decisão, não vale."""

    def __init__(self, cipher: DataCipher) -> None:
        self.cipher = cipher
        self.trust_plaintext = False

    applies = staticmethod(applies)

    def open_value(self, collection: str, db_name: str, doc_id: object, path: Path, value: Any) -> Any:
        """O texto puro de um valor guardado; ``UnreadableSecret`` (vale ``""``) quando este processo não consegue lê-lo."""
        if not isinstance(value, str) or not value or isinstance(value, UnreadableSecret):
            return value
        if not self.cipher.available:
            return UnreadableSecret(value)
        if not is_encrypted(value):
            if self.trust_plaintext:
                return value  # legado em texto puro: vale até ser regravado (cifrado)
            logger.warning(
                "Token em texto puro fora de um banco legado (campo %s): tratado como ausente e nunca cifrado.",
                log_label(path),
            )
            return UnreadableSecret(
                value
            )  # preservado: se a marca não pôde ser lida nesta subida, o legado não se perde
        try:
            return self.cipher.decrypt(value, field_aad(collection, db_name, doc_id, path))
        except DecryptFailed as error:
            logger.warning(
                "Token guardado não decifrado (campo %s, motivo %s): tratado como ausente e mantido no banco como está.",
                log_label(path),
                error.reason,
            )
            return UnreadableSecret(value)

    def open_doc(self, doc: Mapping[str, Any], doc_id: object, collection: str, db_name: str) -> dict[str, Any]:
        opened = dict(doc)
        for path in secret_paths(collection, db_name, doc_id, doc):
            value = get_path(opened, path)
            plain = self.open_value(collection, db_name, doc_id, path, value)
            if plain is not value:
                opened = with_path(opened, path, plain)
        return opened

    def seal_value(self, collection: str, db_name: str, doc_id: object, path: Path, value: Any) -> Any:
        """O valor que vai ao banco. Um valor ilegível volta como estava; sem chave, token novo levanta ``DataKeyMissing``."""
        if isinstance(value, UnreadableSecret):
            return value.raw
        if not isinstance(value, str) or not value:
            return value
        if is_encrypted(value):
            # Só chega aqui se alguém passou adiante o valor cifrado cru (a leitura já decifra): é recifrado com a chave atual e
            # para ESTE documento e campo; o que não decifra volta como veio (nunca vira texto puro nem some).
            opened = self.open_value(collection, db_name, doc_id, path, value)
            if isinstance(opened, UnreadableSecret) or not opened:
                return opened.raw if isinstance(opened, UnreadableSecret) else opened
            value = opened
        if not self.cipher.available:
            logger.error(
                "Token não guardado (campo %s): EMPIREMUSE_DATA_KEY não configurada; texto puro nunca vai ao banco.",
                log_label(path),
            )
            raise DataKeyMissing("EMPIREMUSE_DATA_KEY não configurada")
        return self.cipher.encrypt(value, field_aad(collection, db_name, doc_id, path))

    def seal_doc(self, doc: Mapping[str, Any], doc_id: object, collection: str, db_name: str) -> dict[str, Any]:
        """Cópia de ``doc`` com os tokens cifrados. Sem chave, token novo levanta ``DataKeyMissing`` e nada é gravado."""
        sealed = dict(doc)
        for path in secret_paths(collection, db_name, doc_id, doc):
            value = get_path(sealed, path)
            stored = self.seal_value(collection, db_name, doc_id, path, value)
            if stored is not value:
                sealed = with_path(sealed, path, stored)
        return sealed
