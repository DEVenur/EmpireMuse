"""A contagem das mais tocadas pelos eventos de verdade do player e do Discord: privada em qualquer momento não conta, um servidor soma no
máximo 1 por música e dia, a escondida não volta, e nada diz quem, onde nem a que horas (PT-35, PT-36)."""

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from empiremuse import wavelink
from empiremuse.cogs.track_counts import TrackCountsCog
from empiremuse.i18n import get_i18n
from empiremuse.utils.db import LocalDatabase
from empiremuse.utils.hardreset import hard_reset
from empiremuse.utils.music.models import event_steps
from empiremuse.utils.track_counts import CountsUnavailable, Hidden, TrackCounts, hidden_target
from tests.support.live_world import LiveWorld, join_pools, tune

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]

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
            world.player.node = NS(identifier="n")
            world.bot.shard_count = 1
            self.private(world, False)
        self.cog = TrackCountsCog(self.worlds[0].bot)

    @staticmethod
    def private(world, private):
        world.channel.permissions_for = lambda who: NS(view_channel=not private, connect=True)

    async def event(self, world, kind, **data):
        await event_steps._he_dispatch(world.player, kind({"player": world.player, "node": NS(identifier="n"), **data}))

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

    def fill(self, *counts):
        """Músicas já contadas hoje, direto no banco."""
        table = self.pool.database._connect["global"]["track_counts"]
        for n, count in enumerate(counts):
            song = hidden_target(video(n))
            doc = {"day": "2026-12-21", "source": "youtube", "title": f"Música {n}", "author": "A", "url": song.url}
            table.insert_one({"_id": f"2026-12-21:{song.key}", **doc, "n": count})


@pytest.fixture
def stage(tmp_path, monkeypatch):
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


async def test_a_song_asked_in_a_public_call_counts_with_only_the_song_and_the_day(stage):
    world = stage()
    await world.play()

    [doc] = world.docs()
    assert doc == {
        "_id": f"2026-12-21:{hidden_target(URL).key}",
        "day": "2026-12-21",
        "source": "youtube",
        "title": "Música m",
        "author": "Artista",
        "duration_ms": 200_000,
        "url": URL,
        "cover_url": "https://i.example.com/c.jpg",
        "n": 1,
    }


async def test_off_by_default_nothing_is_counted(stage):
    world = stage(enabled=False)
    await world.play()

    assert world.docs() == []


async def turns_private_at_the_end(stage, world):
    stage.private(world, True)


async def bot_out_of_the_call(stage, world):
    world.guild.me.voice = None


async def shard_down(stage, world):
    world.gateway = False


async def guild_unavailable(stage, world):
    world.guild.unavailable = True


@pytest.mark.parametrize("change", [turns_private_at_the_end, bot_out_of_the_call, shard_down, guild_unavailable])
async def test_private_or_unknown_at_the_start_or_at_the_end_does_not_count(stage, change):
    at_the_end, at_the_start = stage(), stage()
    await at_the_end.play(middle=lambda world: change(at_the_end, world))
    await change(at_the_start, at_the_start.worlds[0])
    await at_the_start.play()

    assert at_the_end.docs() == at_the_start.docs() == []


async def closed_and_opened(stage, world):
    """Os dois eventos chegam juntos: quando o primeiro é visto, a call já voltou a ser pública."""
    before = NS(id=world.channel.id, overwrites={"everyone": "fechada"})
    await stage.cog.call_permissions_changed(before, world.channel)


async def everyone_lost_the_view(stage, world):
    before, after = (NS(permissions=p, guild=world.guild, is_default=lambda: True) for p in (0, 1))
    await stage.cog.everyone_changed(before, after)


async def moved_and_back(stage, world):
    member = NS(id=world.bot.user.id, guild=world.guild)
    await stage.cog.changed_call(member, NS(channel=NS(id=9)), NS(channel=world.channel))


async def shard_dropped(stage, world):
    await stage.cog.shard_lost(0)


async def guild_dropped(stage, world):
    await stage.cog.guild_lost(world.guild)


@pytest.mark.parametrize(
    "change", [closed_and_opened, everyone_lost_the_view, moved_and_back, shard_dropped, guild_dropped]
)
async def test_a_change_in_the_middle_does_not_count_even_if_the_call_is_public_again(stage, change):
    world = stage()
    await world.play(middle=lambda server: change(world, server))

    assert world.docs() == []


async def renamed(stage, world):
    await stage.cog.call_permissions_changed(NS(id=world.channel.id, overwrites={}), world.channel)


async def other_channel(stage, world):
    after = NS(id=999, guild=world.guild, overwrites={})
    await stage.cog.call_permissions_changed(NS(id=999, overwrites={"everyone": 1}), after)


async def someone_joined(stage, world):
    await stage.cog.changed_call(NS(id=1, guild=world.guild), NS(channel=None), NS(channel=world.channel))


@pytest.mark.parametrize("change", [renamed, other_channel, someone_joined])
async def test_what_does_not_change_the_call_still_counts(stage, change):
    world = stage()
    await world.play(middle=lambda server: change(world, server))

    assert world.total() == 1


@pytest.mark.parametrize(
    "song",
    [
        {"autoplay": True},
        {"requester": 901},  # o próprio bot: autoplay e rádio
        {"requester": 0},
        {"stream": True},
        {"url": "https://cdn.example.com/a.mp3"},
        {"url": "https://soundcloud.com/artista/musica/s-AbC123"},
        {"url": "https://soundcloud.com/artista/musica?secret_token=s-AbC123"},
    ],
)
async def test_autoplay_live_direct_and_secret_songs_do_not_count(stage, song):
    world = stage()
    await world.play(**song)

    assert world.docs() == []


@pytest.mark.parametrize("mode", ["radio_id", "radio_mode", "radio_custom"])
async def test_a_radio_does_not_count(stage, mode):
    world = stage()
    server = world.worlds[0]
    setattr(server.player, mode, True)
    world.counts.playback_started(server.bot, server.player, tune("m", url=URL))

    assert world.counts._playing == {}


async def test_the_pause_does_not_count_as_heard(stage):
    world = stage()

    async def paused(server):
        world.counts.playback_paused(server.bot, server.player, True)
        world.now += 500
        world.counts.playback_paused(server.bot, server.player, False)

    await world.play(seconds=90, middle=paused)
    assert world.docs() == []
    await world.play(seconds=100, middle=paused)
    assert world.total() == 1


async def test_one_server_adds_one_per_song_and_day_and_the_set_goes_at_midnight(stage):
    world = stage(servers=2)
    first, second = world.worlds
    for server in (first, first, second):
        await world.play(server)
    assert world.total() == 2 and len(world.docs()) == 1

    world.wall += DAY / 2 + 1
    world.counts._turn_day()  # o que o relógio marcado para a meia-noite chama
    assert world.counts._counted == set()
    await world.play(first)

    assert sorted((doc["day"], doc["n"]) for doc in world.docs()) == [("2026-12-21", 2), ("2026-12-22", 1)]


async def test_after_35_days_the_document_is_gone(stage):
    world = stage()
    world.fill(20)
    for days, left in ((34, 1), (35, 0)):
        world.wall = NOON + days * DAY
        await world.counts._prune(datetime.fromtimestamp(world.wall, UTC).date().isoformat())
        assert len(world.docs()) == left


async def test_a_hidden_song_leaves_at_once_and_stays_out_after_a_restart_and_a_hardreset(stage, tmp_path, monkeypatch):
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path))
    world = stage()
    world.fill(*[20] * 11)
    target = hidden_target(video(3))
    assert len(await world.counts.top()) == 11

    await world.counts.hide(target)
    now = [song.item_id for song in await world.counts.top()]
    world.pool.radio = NS(manager=NS(known_radios=lambda: [], stop_radios=AsyncMock()), forget_all=lambda: None)
    world.pool.user_prefix_cache, world.pool.guild_prefix_cache = {}, {}
    await hard_reset(world.pool, author_id=1)
    wiped = world.docs()
    world.fill(*[20] * 11)
    restarted = TrackCounts(world.pool, enabled=True, clock=lambda: 0.0, wall_clock=lambda: NOON)

    assert target.key not in now and len(now) == 10
    assert wiped == [] and await world.counts.hidden() == [target]
    assert target.key not in [song.item_id for song in await restarted.top()]
    assert await restarted.show(target.key) and not await restarted.show(target.key)
    assert len(await restarted.top()) == 11


async def test_without_the_hidden_list_there_is_no_list(stage, monkeypatch):
    world = stage()
    world.fill(*[20] * 11)
    query = world.pool.database.query_data

    async def broken(*args, db_name, **kwargs):
        if db_name == "track_hidden":
            raise OSError
        return await query(*args, db_name=db_name, **kwargs)

    monkeypatch.setattr(world.pool.database, "query_data", broken)
    with pytest.raises(CountsUnavailable):
        await world.counts.top()


async def test_the_log_never_says_the_song_the_server_or_the_count(stage, caplog, monkeypatch):
    world = stage()
    monkeypatch.setattr(world.pool.database, "add_one", AsyncMock(side_effect=OSError(f"{URL} Música m servidor 1")))
    with caplog.at_level(logging.DEBUG, logger="empiremuse.utils.track_counts"):
        await world.play()

    [record] = [each for each in caplog.records if each.name == "empiremuse.utils.track_counts"]
    assert record.getMessage() == "Mais tocadas: o banco falhou em add_one (OSError)"
    assert record.exc_info is None


async def test_the_owner_command_hides_and_shows_by_link_or_key(stage):
    world = stage()
    world.pool.i18n = get_i18n()
    ctx = NS(guild=None, send=AsyncMock())
    key = hidden_target(URL).key

    async def run(*args, **kwargs):
        await world.cog.most_played.callback(world.cog, ctx, *args, **kwargs)
        assert ctx.send.await_args.kwargs["allowed_mentions"].everyone is False
        return ctx.send.await_args.args[0]

    assert key in await run("esconder", target=f"<{URL}>")
    assert await world.counts.hidden() == [Hidden(key, URL)]
    assert key in await run()
    await run("hide", target="https://example.com/a.mp3")
    assert len(await world.counts.hidden()) == 1
    await run("mostrar", target=key)
    assert await world.counts.hidden() == []
