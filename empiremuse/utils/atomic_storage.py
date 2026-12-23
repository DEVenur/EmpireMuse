"""O arquivo do banco local gravado de forma atômica.

O ``JSONStorage`` do TinyDB regrava o arquivo no lugar: uma queda no meio corrompe todos os documentos dele, inclusive os apagamentos
pendentes. Aqui a gravação vai para um temporário ao lado, com ``fsync``, e só então toma o lugar (``os.replace``).
"""

from __future__ import annotations

import codecs
import errno
import json
import os
import stat
from contextlib import suppress
from typing import Any

from tinydb.storages import JSONStorage

TEMP_SUFFIX = ".tmp"
NO_DIRECTORY_SYNC = frozenset({errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP})


class AtomicWriteStorage(JSONStorage):
    def __init__(self, path: str, **kwargs: Any) -> None:
        super().__init__(path, **kwargs)
        self._path = os.path.realpath(path)  # um link continua sendo link
        # o que uma queda deixou pela metade: pode ter dados já apagados
        with suppress(FileNotFoundError):
            os.unlink(self._path + TEMP_SUFFIX)

    def write(self, data: Any) -> None:
        serialized = json.dumps(data, **self.kwargs)
        current = os.stat(self._path)
        temporary = self._path + TEMP_SUFFIX
        # o nome é fixo: o que estiver nele (até um link) sai, e o arquivo é sempre um novo, sem seguir link
        with suppress(FileNotFoundError):
            os.unlink(temporary)
        created = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with open(created, "w") as handle:
                if hasattr(os, "fchown"):
                    with suppress(OSError):
                        os.fchown(handle.fileno(), current.st_uid, current.st_gid)
                os.fchmod(handle.fileno(), stat.S_IMODE(current.st_mode))
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            self._handle.close()  # o Windows não troca um arquivo aberto
            try:
                os.replace(temporary, self._path)
            finally:
                self._handle = codecs.open(self._path, "r+")
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)
        _sync_directory(os.path.dirname(self._path))


def _sync_directory(path: str) -> None:
    """Grava a troca do nome. Só o "este sistema não sincroniza diretório" é ignorado; qualquer outra falha sobe."""
    if os.name == "nt":  # o Windows não abre um diretório
        return
    try:
        handle = os.open(path, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)
    except OSError as error:
        if error.errno not in NO_DIRECTORY_SYNC:
            raise
