"""O arquivo do banco local gravado de forma atômica.

O ``JSONStorage`` do TinyDB regrava o arquivo no lugar: uma queda no meio corrompe todos os documentos dele, inclusive os apagamentos
pendentes. Aqui a gravação vai para um temporário ao lado, com ``fsync``, e só então toma o lugar (``os.replace``).
"""

from __future__ import annotations

import codecs
import json
import os
import stat
from contextlib import suppress
from typing import Any

from tinydb.storages import JSONStorage

TEMP_SUFFIX = ".tmp"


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
        try:
            with open(temporary, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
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
    """Grava a troca do nome. Onde o sistema não abre nem sincroniza diretório (Windows), fica como está."""
    with suppress(OSError):
        handle = os.open(path, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)
