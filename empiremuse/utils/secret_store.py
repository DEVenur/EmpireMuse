"""Acesso CRU aos tokens guardados, só para a subida e a migração de ADR-0009 (``utils/data_secrets.py``): sem codec e sem cache.

Um adaptador por backend sobre o ``_connect`` de ``utils/db.py``. Os escopos são os lógicos (``secret_fields.USERS_SCOPE`` e
``YOUTUBE_SCOPE``); ``database`` troca só o banco físico (o teste contra o mongod real usa um banco descartável).
"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Optional, Protocol, Union

from empiremuse.utils.data_cipher import ENCRYPTED_PREFIX
from empiremuse.utils.db import LocalDatabase, MongoDatabase
from empiremuse.utils.secret_fields import (
    USER_SECRET_FIELDS,
    USER_SECRET_TOPS,
    USERS_SCOPE,
    YOUTUBE_DOC_ID,
    YOUTUBE_SCOPE,
    get_path,
)

Scope = tuple[str, str]
_V1 = f"{ENCRYPTED_PREFIX}v1:"


class SecretStore(Protocol):
    async def user_page(self, after_id: Optional[str], limit: int, *, skip_kid: Optional[str]) -> list[dict]: ...

    async def users_matching(self, pattern: str, limit: int) -> list[dict]: ...

    async def youtube_doc(self) -> Optional[dict]: ...

    async def replace_field_if_unchanged(self, scope: Scope, id_: str, field: str, old: Any, new: Any) -> bool: ...


def _pending(value: object, skip_kid: Optional[str]) -> bool:
    """Valor de token não vazio que ainda não está na chave ``skip_kid`` (``None`` = todo token não vazio)."""
    if not isinstance(value, str) or not value:
        return False
    return skip_kid is None or not value.startswith(f"{_V1}{skip_kid}:")


def _projected(doc: dict) -> dict:
    return {"_id": str(doc.get("_id")), **{top: deepcopy(doc[top]) for top in USER_SECRET_TOPS if top in doc}}


class LocalSecretStore:
    """O TinyMongo guarda a tabela inteira na memória: a página filtra os candidatos e só eles são ordenados."""

    def __init__(self, database: LocalDatabase, *, physical: str = USERS_SCOPE[0]) -> None:
        self._db, self._physical = database, physical

    def _table(self, scope: Scope) -> Any:
        return self._db._connect[self._physical][scope[1]]

    async def user_page(self, after_id: Optional[str], limit: int, *, skip_kid: Optional[str]) -> list[dict]:
        candidates = [
            _projected(doc)
            for doc in self._table(USERS_SCOPE).find({})
            if (after_id is None or str(doc.get("_id")) > after_id)
            and any(_pending(get_path(doc, path), skip_kid) for path in USER_SECRET_FIELDS)
        ]
        return sorted(candidates, key=lambda doc: doc["_id"])[:limit]

    async def users_matching(self, pattern: str, limit: int) -> list[dict]:
        regex = re.compile(pattern)
        found = []
        for doc in self._table(USERS_SCOPE).find({}):
            values = (get_path(doc, path) for path in USER_SECRET_FIELDS)
            if any(isinstance(value, str) and regex.match(value) for value in values):
                found.append(_projected(doc))
                if len(found) >= limit:
                    break
        return found

    async def youtube_doc(self) -> Optional[dict]:
        doc = self._table(YOUTUBE_SCOPE).find_one({"_id": YOUTUBE_DOC_ID})
        return deepcopy(doc) if doc else None

    async def replace_field_if_unchanged(self, scope: Scope, id_: str, field: str, old: Any, new: Any) -> bool:
        """Troca o campo de topo só se ainda é ``old`` (sem ``await`` entre ler e gravar; nunca cria documento)."""
        table = self._table(scope)
        stored = table.find_one({"_id": id_})
        if not stored or stored.get(field) != old:
            return False
        table.update_one({"_id": id_}, {"$set": {field: new}})
        return True


class MongoSecretStore:
    def __init__(self, database: MongoDatabase, *, physical: str = USERS_SCOPE[0]) -> None:
        self._db, self._physical = database, physical

    def _collection(self, scope: Scope) -> Any:
        return self._db._connect[self._physical][scope[1]]

    async def user_page(self, after_id: Optional[str], limit: int, *, skip_kid: Optional[str]) -> list[dict]:
        """Só ``_id`` e os campos de token dos documentos com token pendente, por ordem de ``_id`` depois de ``after_id``."""
        condition: dict = {"$type": "string", "$gt": ""}
        if skip_kid is not None:
            condition["$not"] = {"$regex": f"^{re.escape(f'{_V1}{skip_kid}:')}"}
        pending: dict = {"$or": [{".".join(path): dict(condition)} for path in USER_SECRET_FIELDS]}
        flt = pending if after_id is None else {"$and": [pending, {"_id": {"$gt": after_id}}]}
        cursor = (
            self._collection(USERS_SCOPE).find(flt, {top: 1 for top in USER_SECRET_TOPS}).sort("_id", 1).limit(limit)
        )
        return [doc async for doc in cursor]

    async def users_matching(self, pattern: str, limit: int) -> list[dict]:
        flt = {"$or": [{".".join(path): {"$regex": pattern}} for path in USER_SECRET_FIELDS]}
        cursor = self._collection(USERS_SCOPE).find(flt, {top: 1 for top in USER_SECRET_TOPS}).limit(limit)
        return [doc async for doc in cursor]

    async def youtube_doc(self) -> Optional[dict]:
        return await self._collection(YOUTUBE_SCOPE).find_one({"_id": YOUTUBE_DOC_ID})

    async def replace_field_if_unchanged(self, scope: Scope, id_: str, field: str, old: Any, new: Any) -> bool:
        """Filtro atômico no servidor, sem upsert. ``old`` é o valor como veio do banco: um subdocumento casa só com a mesma ordem
        de campos, e a leitura crua a preserva."""
        result = await self._collection(scope).update_one({"_id": id_, field: old}, {"$set": {field: new}})
        return result.modified_count == 1


def secret_store(database: Union[LocalDatabase, MongoDatabase]) -> SecretStore:
    if isinstance(database, MongoDatabase):
        return MongoSecretStore(database)
    return LocalSecretStore(database)
