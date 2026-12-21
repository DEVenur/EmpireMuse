"""O ISRC, o código de uma gravação: serve para achar a mesma música em outro site. Regra pura.

Ele entra numa busca do nó de áudio, então só sai daqui na forma exata; o que não vale é descartado e a música é buscada pelo título.
"""

from __future__ import annotations

import re
from typing import Optional

_ISRC = re.compile(r"[A-Z0-9]{12}", re.ASCII)


def valid_isrc(value: object) -> Optional[str]:
    """O código em maiúsculas e sem hífens, ou ``None`` se não tem a forma de um."""
    if not isinstance(value, str) or not value.isascii():  # fora do ASCII, uma letra pode virar outra em maiúscula
        return None
    code = value.replace("-", "").upper()
    return code if _ISRC.fullmatch(code) is not None else None
