"""ERR-65FEA7 (b): busca comum troca o candidato sem stream e termina ao esgotar as opções."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from empiremuse.utils.music.models.player_autoqueue import PlayerAutoqueueMixin
from empiremuse.utils.music.models.tracks import PartialTrack

pytestmark = [pytest.mark.asyncio, pytest.mark.regression]


def candidate(identifier):
    return SimpleNamespace(
        id=identifier,
        title="Song",
        author="Artist",
        duration=180_000,
        thumb="",
        is_stream=False,
        info={"sourceName": "soundcloud", "uri": f"https://example.invalid/{identifier}"},
    )


def resolver(results):
    return SimpleNamespace(
        native_yt=False,
        node=SimpleNamespace(
            get_tracks=AsyncMock(return_value=results),
            info={"sourceManagers": []},
            partial_providers=["scsearch:{title} - {author}"],
        ),
        bot=SimpleNamespace(pool=SimpleNamespace(partial_track_cache={}), user=SimpleNamespace(id=1)),
    )


def partial():
    return PartialTrack(title="Song", author="Artist", duration=180_000, source_name="spotify")


@pytest.mark.parametrize("rejected", [["a"], ["a", "b"]])
async def test_resolution_never_falls_back_to_a_rejected_candidate(rejected):
    track = partial()
    track.info["extra"]["rejected"] = rejected
    player = resolver([candidate(identifier) for identifier in rejected])

    await PlayerAutoqueueMixin.resolve_track(player, track)

    assert track.id is None
    assert player.bot.pool.partial_track_cache == {}


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    from empiremuse.utils.music.models import event_steps

    sleep = AsyncMock()
    monkeypatch.setattr(event_steps.asyncio, "sleep", sleep)
    return sleep


def playback_world(results):
    from tests.audio.test_playback_retry_youtube import make_player

    track = partial()
    player = make_player(track)
    search = resolver(results)
    player.node.__dict__.update(search.node.__dict__)
    player.bot.pool = search.bot.pool

    async def resolve(track, force=False):
        await PlayerAutoqueueMixin.resolve_track(player, track, force=force)

    player.resolve_track = AsyncMock(side_effect=resolve)
    return player, track


async def test_the_shared_cache_forgets_the_candidate_without_stream(no_wait):
    """Outra faixa igual (outro servidor) resolvida pelo cache não recebe o candidato que o nó já recusou; a troca espera o intervalo."""
    from empiremuse.utils.music.models.event_steps import SAME_TRACK_RETRY_DELAY, _he_dispatch
    from tests.audio.test_playback_retry_youtube import fail

    player, track = playback_world([candidate("a"), candidate("b")])
    player.node.info["sourceManagers"] = ["soundcloud"]
    player.node.only_use_native_search_providers = False
    await player.resolve_track(track)

    await _he_dispatch(player, fail(player, "soundy-plugin", "No playable stream found"))
    other = partial()
    await PlayerAutoqueueMixin.resolve_track(player, other)

    assert other.id == "b"
    player.node.get_tracks.assert_awaited_once()  # a segunda faixa veio do cache
    no_wait.assert_any_await(SAME_TRACK_RETRY_DELAY)


@pytest.mark.parametrize("source", ["spotify", "last.fm"])
async def test_common_search_track_retries_next_candidate_before_dropping(source):
    from empiremuse.utils.music.models.event_steps import _he_dispatch
    from tests.audio.test_playback_retry_youtube import fail

    player, track = playback_world([candidate("a"), candidate("b")])
    track.info["sourceName"] = source
    player.node.info["sourceManagers"] = ["soundcloud"]
    player.node.only_use_native_search_providers = False
    await player.resolve_track(track)

    await _he_dispatch(player, fail(player, "soundy-plugin", "No playable stream found"))

    assert track.id == "b"
    assert track.info["extra"]["resolved_by_search"] is True
    assert player.node.get_tracks.call_args.args[0].startswith("scsearch:")
    assert list(player.queue) == [track]
    assert track not in player.failed_tracks
    assert player.locked is False
    player.process_next.assert_awaited_once()
    player.report_error.assert_not_awaited()


@pytest.mark.parametrize("count", [1, 2, 5])
async def test_no_stream_failures_stop_when_candidates_or_retry_budget_run_out(count):
    from empiremuse.utils.music.models.event_steps import _he_dispatch
    from tests.audio.test_playback_retry_youtube import fail

    player, track = playback_world([candidate(str(i)) for i in range(count)])
    await player.resolve_track(track)
    attempted = []
    for _ in range(6):
        attempted.append(track.id)
        await _he_dispatch(player, fail(player, "soundy-plugin", "No playable stream found"))
        if not player.queue:
            break
        player.current = player.queue.popleft()

    assert len(attempted) == min(count, 4)  # primeira escolha + até 3 trocas
    assert len(attempted) == len(set(attempted))
    assert track in player.failed_tracks
    assert player.locked is False
    assert not player.queue


@pytest.mark.parametrize("marker", [None, False, 1, "true"])
async def test_direct_or_unmarked_track_is_not_retried(marker):
    from empiremuse.utils.music.models.event_steps import _he_dispatch
    from tests.audio.test_playback_retry_youtube import fail

    player, track = playback_world([candidate("a"), candidate("b")])
    track.id = "direct-encoded"
    if marker is not None:
        track.info["extra"]["resolved_by_search"] = marker

    await _he_dispatch(player, fail(player, "soundy-plugin", "No playable stream found"))

    player.resolve_track.assert_not_awaited()
    assert not player.queue
    assert track in player.failed_tracks


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("source", ["spotify", "http", "soundcloud"])
async def test_selection_records_current_resolution_path_even_over_an_old_marker(source, cached):
    from empiremuse.utils.music.models.autoqueue_steps import _rt_cache_key

    track = partial()
    track.info["sourceName"] = source
    track.info["uri"] = "https://example.invalid/track"
    track.info["extra"]["resolved_by_search"] = source != "spotify"
    player = resolver([candidate("a")])
    player.node.info["sourceManagers"] = ["soundcloud"]
    player.node.only_use_native_search_providers = False
    if cached:
        player.bot.pool.partial_track_cache[_rt_cache_key(track, source != "spotify")] = [candidate("a")]

    await PlayerAutoqueueMixin.resolve_track(player, track)

    assert track.id == "a"
    assert track.info["extra"]["resolved_by_search"] is (source == "spotify")


def named(source, **info):
    track = PartialTrack(title="Song", author="Artist", duration=180_000, source_name=source)
    track.info.update(info)
    return track


async def test_each_song_comes_from_its_own_search():
    links = [named("soundcloud", uri=f"https://example.invalid/{name}") for name in "ab"]
    isrcs = ["BRABC2600001", "BRABC2600002"]
    codes = [named("spotify", isrc=isrc) for isrc in isrcs]
    text = named("soundcloud", title="https://example.invalid/a")
    players = [resolver(None), resolver(None)]
    shared = players[0].bot = players[1].bot
    for player in players:
        player.node.get_tracks = AsyncMock(side_effect=lambda query, **kw: [candidate(query)])
        player.node.partial_providers = ["{isrc}", "scsearch:{title}"]
        player.node.only_use_native_search_providers = False
    linked, searched = players
    linked.node.info["sourceManagers"] = ["soundcloud"]
    again = named("soundcloud", uri=links[0].uri)

    for player, track in (
        *((linked, t) for t in links),
        *((searched, t) for t in codes),
        (searched, text),
        (linked, again),
    ):
        await PlayerAutoqueueMixin.resolve_track(player, track)

    assert [track.id for track in links] == [track.uri for track in links]
    assert [track.id for track in codes] == isrcs
    assert text.id == "scsearch:https://example.invalid/a"
    assert (again.id, linked.node.get_tracks.await_count) == (links[0].id, 2)  # o mesmo link é buscado uma vez
    assert len(shared.pool.partial_track_cache) == 5


@pytest.mark.parametrize(
    "isrc",
    ['BRABC26"0001', "BRABC26000012", "BRABC2600001\n", "BRABC260000\u0661", "\u0131RABC2600001", {"$ne": 1}, 5, None],
)
async def test_a_broken_recording_code_never_reaches_the_node(isrc):
    player, track = resolver(None), named("spotify", isrc=isrc)
    player.node.get_tracks = AsyncMock(side_effect=lambda query, **kw: [candidate(query)])
    player.node.partial_providers = ['ytsearch:"{isrc}"', "scsearch:{title}"]
    player.node.only_use_native_search_providers = False

    await PlayerAutoqueueMixin.resolve_track(player, track)

    assert [call.args[0] for call in player.node.get_tracks.await_args_list] == ["scsearch:Song"]


@pytest.mark.regression
@pytest.mark.parametrize("change", [{"title": "Another"}, {"author": "Another"}])
async def test_songs_that_differ_only_in_title_or_in_authors_do_not_share_a_search(change):
    player = resolver(None)
    player.node.get_tracks = AsyncMock(side_effect=lambda query, **kw: [candidate(query)])
    player.node.partial_providers = ["scsearch:{author} {title}"]
    player.node.only_use_native_search_providers = False
    songs = [named("spotify"), named("spotify", **change)]

    for song in songs:
        await PlayerAutoqueueMixin.resolve_track(player, song)

    assert songs[0].id == "scsearch:Artist Song"
    assert songs[1].id == "scsearch:{author} {title}".format(**{"author": "Artist", "title": "Song", **change})


# ---------------------------------------------------------------------- a gravação certa (T-1104)

BOT, PERSON = 1, 7


def found(identifier, title="Song", duration=180_000):
    row = candidate(identifier)
    row.title, row.duration = title, duration
    return row


async def resolved(results, *, requester=BOT, title="Song", duration=180_000):
    track = PartialTrack(title=title, author="Artist", duration=duration, source_name="spotify", requester=requester)
    await PlayerAutoqueueMixin.resolve_track(resolver(results), track)
    return track.id


@pytest.mark.critical
@pytest.mark.parametrize("wrong", ["Song (Ao Vivo)", "Song - Karaoke Version", "Song (Cover)"])
async def test_another_recording_is_passed_over_even_with_the_right_duration(wrong):
    assert await resolved([found("wrong", wrong), found("right")]) == "right"


@pytest.mark.critical
async def test_a_live_recording_asked_by_title_is_accepted():
    assert await resolved([found("live", "Song (Ao Vivo)")], title="Song (Ao Vivo)") == "live"


@pytest.mark.critical
@pytest.mark.parametrize(
    ("results", "bot_plays"),
    [
        ([found("live", "Song (Live)")], None),
        ([found("loop", duration=3_600_000)], None),
        ([found("clip", duration=230_000), found("radio", duration=165_000)], "radio"),
    ],
)
async def test_without_a_good_candidate_the_bot_plays_nothing_wrong_and_a_person_gets_the_first(results, bot_plays):
    assert await resolved(results) == bot_plays
    assert await resolved(results, requester=PERSON) == results[0].id
