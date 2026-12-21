"""Calls com tudo que a tela mostra (nomes, ícones, relógio do player), por cima de ``player_world``. Cada ``LiveWorld`` é um servidor com
o próprio bot; ``join_pools`` junta vários num pool só. O relógio de parede é ``world.wall_ms`` (nada de relógio real)."""

from __future__ import annotations

from types import SimpleNamespace as NS

from tests.support.player_world import BOT_ID, Player, World, song

WALL_MS = 1_700_000_000_000


def tune(uid, requester=1, *, title=None, author="Artista", url=None, thumb="https://i.example.com/c.jpg", **kw):
    track = song(uid, requester, **kw)
    track.single_title, track.author, track.thumb = title or f"Música {uid}", author, thumb
    if url is not None:
        track.uri = url
    return track


class LivePlayer(Player):
    def __init__(self, world, current, queue, **state):
        super().__init__(world, current, queue, **{"volume": 100, "filters": {}, "last_position": 0, **state})
        if "last_update" not in state:  # 0: o nó ainda não mandou a posição desta música
            self.last_update = world.wall_ms

    @property
    def position(self):
        return self.last_position

    @position.setter
    def position(self, value):
        self.last_position = value


class LiveWorld(World):
    """``people`` são os ids na call; ``guild_id`` separa os servidores (o bot é ``900 + guild_id``)."""

    def __init__(self, people=(1, 2, 3), *, guild_id=1, current="atual", requester=1, wall_ms=WALL_MS, **kw):
        self.gid, self.wall_ms = guild_id, wall_ms
        super().__init__(0, current=None, player=LivePlayer, **kw)
        for uid in people:
            self.join(uid)
        bot, player = self.bot, self.player
        bot.user = NS(id=BOT_ID + guild_id, name="Muse", avatar=NS(key="bot-avatar"))
        bot.identifier, bot.ws = f"bot{guild_id}", None  # como o AutoShardedBot de verdade
        bot.get_guild = lambda gid: self.guild if gid == guild_id else None
        player.guild_id, bot.music.players = guild_id, {guild_id: player}
        if current is not None:
            player.current = player.last_track = tune(current, requester) if isinstance(current, str) else current

    def new_guild(self):
        super().new_guild()
        self.guild.id, self.guild.name, self.guild.icon = self.gid, f"Servidor {self.gid}", NS(key="icone")
        self.guild.me.id = BOT_ID + self.gid
        self.channel.id, self.channel.name = 50 + self.gid, "Sala"

    def member(self, uid):
        member = super().member(uid)
        member.display_name, member.avatar = f"Pessoa {uid}", NS(key=f"avatar-{uid}")
        return member


def join_pools(*worlds):
    """Um pool só com os bots de todos os mundos."""
    pool = worlds[0].pool
    pool.get_all_bots = lambda: [world.bot for world in worlds]
    for world in worlds:
        world.pool = world.bot.pool = pool
        world.service.pool = pool
    return pool
