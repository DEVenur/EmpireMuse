"""O ISRC, o código de uma gravação: serve para achar a mesma música em outro site. Regra pura.

Ele entra numa busca do nó de áudio, então só vale na forma exata; o que não vale é descartado e a música é buscada pelo título.
"""

from __future__ import annotations

import re
from typing import Optional

_ISRC = re.compile(r"[A-Z0-9]{12}", re.ASCII)


def valid_isrc(value: object) -> Optional[str]:
    """O próprio código, ou ``None`` se não tem a forma de um."""
    return value if isinstance(value, str) and _ISRC.fullmatch(value) is not None else None
