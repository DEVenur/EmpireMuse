"""O encerramento do pool fecha as rádios (CodeRabbit #200): ticker, health check, relay e tarefas param antes de os bots fecharem."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.regression
@pytest.mark.asyncio
async def test_the_pool_shutdown_closes_the_radios_before_closing_the_bots():
    from empiremuse.utils.client import BotPool

    order = []
    closing_bot = SimpleNamespace(is_closed=lambda: False, close=AsyncMock(side_effect=lambda: order.append("bot")))
    pool = SimpleNamespace(
        heartbeat_task=None,
        logs_task=None,
        update_watch_task=None,
        version_check_task=None,
        playlist_icons_task=None,
        helper_watch_tasks=set(),
        jukebox_panel=None,
        i18n=SimpleNamespace(close=lambda: None),
        get_all_bots=lambda: [closing_bot],
        lavalink_instance=None,
        usage=None,
        user_bans=None,
        player_control=SimpleNamespace(aclose=AsyncMock(side_effect=lambda: order.append("player"))),
        radio=SimpleNamespace(manager=SimpleNamespace(close=AsyncMock(side_effect=lambda: order.append("radio")))),
    )

    await BotPool.shutdown(pool)

    assert order == ["radio", "player", "bot"]


@pytest.mark.regression
@pytest.mark.asyncio
async def test_cancelled_bot_close_still_flushes_usage_counts_and_logs(monkeypatch):
    import asyncio
    from unittest.mock import Mock

    from empiremuse.utils import client

    closing = asyncio.Event()

    async def blocked():
        closing.set()
        await asyncio.Event().wait()

    pool = client.BotPool.__new__(client.BotPool)
    pool.user_bans = pool.heartbeat_task = pool.logs_task = pool.update_watch_task = None
    pool.version_check_task = pool.playlist_icons_task = pool.jukebox_panel = pool.lavalink_instance = None
    pool.helper_watch_tasks = set()
    pool.i18n = Mock()
    pool.get_all_bots = lambda: [SimpleNamespace(is_closed=lambda: False, close=blocked)]
    pool.usage = SimpleNamespace(close=AsyncMock())
    pool.track_counts = SimpleNamespace(aclose=AsyncMock())
    flush = Mock()
    monkeypatch.setattr(client, "flush_logging", flush)
    task = asyncio.create_task(pool.shutdown(0))
    await asyncio.wait_for(closing.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    pool.usage.close.assert_awaited_once()
    pool.track_counts.aclose.assert_awaited_once()
    flush.assert_called_once()
