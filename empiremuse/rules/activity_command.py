"""Em que servidores o ``/player`` aparece (``ACTIVITY_COMMAND_GUILDS``). Regra pura."""

from __future__ import annotations

import re

COMMAND = "player"
ALL = "all"
EVERYWHERE = (ALL,)
_SNOWFLAKE = re.compile(r"[1-9][0-9]{14,19}", re.ASCII)


def command_guilds(raw: object) -> tuple[tuple[int, ...] | tuple[str], int]:
    """Os servidores (sem repetir), ou ``EVERYWHERE``, e quantos itens não valem.

    Só ``all`` sozinho vale para todos: junto de outra coisa é um item inválido, porque um engano nunca pode publicar o comando em todo lugar.
    """
    items = [item for item in (part.strip() for part in str(raw or "").split(",")) if item]
    if [item.casefold() for item in items] == [ALL]:
        return EVERYWHERE, 0
    valid = [item for item in items if _SNOWFLAKE.fullmatch(item)]
    return tuple(dict.fromkeys(int(item) for item in valid)), len(items) - len(valid)
