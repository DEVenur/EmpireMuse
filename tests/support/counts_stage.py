"""Calls públicas com um contador só das mais tocadas, pelos eventos de verdade do player, do nó e do Discord. O relógio é ``stage.now`` e a
hora é ``stage.wall`` (nada de relógio real)."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from empiremuse import wavelink
from empiremuse.cogs.track_counts import TrackCountsCog
from empiremuse.utils.db import LocalDatabase
from empiremuse.utils.music.models import event_steps
from empiremuse.utils.track_counts import TrackCounts, hidden_target
from tests.support.live_world import LiveWorld, join_pools, tune

NOON = datetime(2026, 12, 21, 12, tzinfo=UTC).timestamp()
DAY = 86_400.0
URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def video(n):
    return f"https://www.youtube.com/watch?v=video{n:06d}"


class Stage:
    """``servers`` servidores, cada um com o bot dele numa call pública, e um contador só."""

    def __init__(self, folder, servers=1, enabled=True):
        self.now, self.wall = 0.0, NOON
        self.worlds = [LiveWorld(guild_id=n) for n in range(1, servers + 1)]
        self.pool = join_pools(*self.worlds)
        self.pool.database = self.pool.local_database = LocalDatabase(str(folder))
        self.counts = self.pool.track_counts = TrackCounts(
            self.pool, enabled=enabled, clock=lambda: self.now, wall_clock=lambda: self.wall
        )
        self.pool.servers = NS(main_bot=lambda: self.worlds[0].bot, forget_all=lambda: None)
        for world in self.worlds:
            world.guild.default_role = NS(id=world.gid)
            world.channel.guild, world.channel.overwrites = world.guild, {}
            world.player.node, world.player.auto_pause, world.player.sent_from = self.node(world), False, 0
            world.bot.shard_count = 1
            self.private(world, False)
        self.cog = TrackCountsCog(self.worlds[0].bot)

    @staticmethod
    def private(world, private):
        world.channel.permissions_for = lambda who: NS(view_channel=not private, connect=True)

    def node(self, world, name="n"):
        """Um nó de áudio: guarda o que recebeu e devolve os eventos ao player."""

        async def on_event(event):
            await event_steps._he_dispatch(world.player, event)

        return NS(
            identifier=name,
            version=4,
            is_available=True,
            session_id=None,
            players={world.gid: world.player},
            update_player=AsyncMock(),
            on_event=on_event,
        )

    async def event(self, world, kind, **data):
        await event_steps._he_dispatch(world.player, kind({"player": world.player, "node": world.player.node, **data}))

    async def fire(self, name, *args):
        """O evento do Discord ou do Wavelink, pelo nome com que o cog se registrou."""
        heard = [listener for registered, listener in self.cog.get_listeners() if registered == name]
        assert heard, name
        for listener in heard:
            await listener(*args)

    async def finish(self, world, seconds):
        self.now += seconds
        await self.event(world, wavelink.TrackEnd, track=world.player.current, reason="FINISHED")
        await self.saved()

    async def play(self, world=None, *, seconds=200, middle=None, **song):
        """Uma música inteira, do início ao fim; ``middle`` acontece na metade."""
        world = world or self.worlds[0]
        world.player.current = tune("m", **{"url": URL, "requester": 1, **song})
        await self.event(world, wavelink.TrackStart, track=world.player.current)
        self.now += seconds / 2
        if middle is not None:
            await middle(world)
        self.now += seconds / 2
        await self.event(world, wavelink.TrackEnd, track=world.player.current, reason="FINISHED")
        await self.saved()

    async def saved(self):
        while self.counts._tasks:
            await asyncio.wait(set(self.counts._tasks))

    def docs(self):
        return list(self.pool.database._connect["global"]["track_counts"].find())

    def total(self):
        return sum(doc["n"] for doc in self.docs())

    def fill(self, *counts, day="2026-12-20"):
        """Músicas já contadas em ``day`` (ontem), direto no banco."""
        table = self.pool.database._connect["global"]["track_counts"]
        for n, count in enumerate(counts):
            song = hidden_target(video(n))
            doc = {"day": day, "source": "youtube", "title": f"Música {n}", "author": "A", "url": song.url}
            table.insert_one({"_id": f"{day}:{song.key}", **doc, "n": count})


def stages(tmp_path, monkeypatch):
    """O corpo da fixture ``stage``: uma função que monta cada palco."""
    for name in ("_he_track_start", "_he_track_end"):
        monkeypatch.setattr(event_steps, name, AsyncMock())
    monkeypatch.setattr(event_steps, "_he_log_track_event", lambda *args: None)
    made = []

    def build(**options):
        made.append(Stage(tmp_path / f"db{len(made)}", **options))
        return made[-1]

    yield build
    for each in made:
        if each.counts._midnight is not None:
            each.counts._midnight.cancel()
