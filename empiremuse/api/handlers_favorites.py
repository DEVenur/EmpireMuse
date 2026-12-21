"""As rotas só das favoritas (contrato do player, I6): a estrela e quais músicas a têm. No resto elas são uma playlist, e as rotas são as de
``handlers_playlists.py``, com a palavra ``favorites`` no lugar do id.
"""

from __future__ import annotations

from typing import Any, Optional

from empiremuse.api.context import ApiContext
from empiremuse.api.handlers_playlists import PlaylistHandler, PlaylistsHandler
from empiremuse.api.writes_playlists import parse_check, parse_star
from empiremuse.player.saved import track_link
from empiremuse.rules.user_playlists import FAVORITES, holding, song_link


class FavoritesHandler(PlaylistHandler):
    """``PUT /playlists/favorites``: põe ou tira a estrela de uma música. Sem ``rev``: vale sobre o que houver na hora."""

    async def put(self, _favorites: str) -> None:
        writer = self.writer()  # antes de ler qualquer coisa: um apagamento daqui em diante descarta a estrela
        asked = parse_star(self.json_body())
        item = (await self.find([asked.song]))[0]
        changed = await self.ask(self.playlists.star(writer, item, asked.on))
        playlist = changed.playlist
        link = song_link(item)
        starred = holding(playlist, link) if link is not None else None  # sem a estrela, nenhuma tem o link
        answer = {
            "on": asked.on,
            "id": playlist.id,
            "rev": playlist.rev,
            "count": len(playlist.items),
            "item_id": starred,
        }
        self.write({**answer, "removed": self.removed(changed.removed)} if changed.removed else answer)


class FavoritesCheckHandler(PlaylistsHandler):
    """``POST /playlists/favorites/check``: destas músicas, as que têm estrela. A que não é achada fica de fora, sem erro."""

    def initialize(self, ctx: ApiContext) -> None:
        super().initialize(ctx)
        self.own_limit = "favorites_check"

    async def post(self) -> None:
        asked = parse_check(self.json_body())
        favorites = await self.ask(self.playlists.favorites(self.user_id))
        links = {song_link(item) for item in favorites.items} - {None}
        playing = self.playing(set(asked.track_ids))
        self.write(
            {
                "rev": favorites.rev,
                "track_ids": [track_id for track_id in asked.track_ids if _link(playing.get(track_id)) in links],
                "refs": [ref for ref in asked.refs if self._ref_link(ref) in links],
            }
        )

    def _ref_link(self, ref: str) -> Optional[str]:
        refs = self.ctx.player_refs
        if (removed := refs.undo(self.user_id, ref)) is not None:
            return song_link(removed)
        return _link(refs.get(self.user_id, ref))


def _link(track: Any) -> Optional[str]:
    link = track_link(track) if track is not None else None
    return link.url if link is not None else None


def favorites_routes() -> list[tuple[str, Any, str]]:
    """(caminho sob o prefixo, handler, caminho do OpenAPI). Antes das de uma playlist qualquer: a palavra também serve de id lá."""
    base = f"/playlists/{FAVORITES}"
    return [
        (f"/playlists/({FAVORITES})", FavoritesHandler, base),
        (f"{base}/check", FavoritesCheckHandler, f"{base}/check"),
    ]
