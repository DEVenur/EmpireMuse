"""A prateleira "Rádios ao vivo" da tela Início: as favoritas do servidor, as estrelas da pessoa e, até 12, as em alta do país do servidor.

Só ids e textos tratados saem daqui: nunca a URL do fluxo nem a do logo (o logo é ``/player/covers/s/<uuid>``).
"""

from __future__ import annotations

from typing import Any, Optional

from empiremuse.player.radio_ops import DIRECTORY_PREFIX
from empiremuse.rules.text import stored_text
from empiremuse.utils.radio.locations import locale_territory

SHELF_SIZE = 12  # até aqui as em alta completam as favoritas
DEFAULT_COUNTRY = "BR"  # sem servidor ou sem país no idioma dele
LOGO_PATH = "/api/v1/player/covers/s/"


def country_of(locale: object) -> str:
    territory = locale_territory(getattr(locale, "value", locale))
    return territory if territory is not None and len(territory) == 2 and territory.isalpha() else DEFAULT_COUNTRY


def _text(value: str, limit: int = 100) -> Optional[str]:
    return stored_text(value, limit, markdown=False) or None  # os nomes do diretório chegam escapados


async def live_shelf(hub: Any, guild_id: Optional[int], user_id: int, country: str) -> list[dict[str, Any]]:
    """``RadioUnavailable`` se o banco das favoritas não respondeu; o diretório fora do ar só encurta a lista."""
    server = [] if guild_id is None else await hub.favorites.list(guild_id)
    mine = await hub.user_favorites.stations(user_id)
    starred = {f.uuid for f in mine}
    favorites = {f.uuid: (f.name, "mine") for f in mine} | {f.uuid: (f.name, "server") for f in server}
    ordered = dict.fromkeys([*(f.uuid for f in server), *favorites])
    known = await hub.directory.details(ordered) if ordered else {}

    def item(uuid: str, ident: str, name: str, origin: str, genre: Any, place: Any) -> dict[str, Any]:
        return {
            "id": ident,
            "name": _text(name) or "—",
            "genre": genre,
            "place": place,
            "logo": LOGO_PATH + uuid if hub.directory.favicon_of(uuid) else None,
            "origin": origin,
            "starred": uuid in starred,
        }

    shelf = []
    for uuid in ordered:
        name, origin = favorites[uuid]
        station = known.get(uuid)
        place = None if station is None else _text(station.country, 40)
        shelf.append(item(uuid, uuid, name, origin, None, place))
    if len(shelf) < SHELF_SIZE:
        for found in await hub.directory.popular(country):
            uuid = found.station.uuid
            if uuid in favorites or hub.health.unavailable(uuid):
                continue
            shelf.append(item(uuid, DIRECTORY_PREFIX + uuid, found.station.name, "popular", found.genre, found.place))
            if len(shelf) >= SHELF_SIZE:
                break
    return shelf
