"""As "Parecidas com <música>" da home (I8b): partem da música da call, valem para a call inteira e só contam para fora o que é público."""

import asyncio
import logging
from types import SimpleNamespace as NS

import pytest

from empiremuse.player.discover import DiscoverUnavailable
from empiremuse.player.similar import NOTHING, SEARCHES, TOTAL_S, SimilarHome
from empiremuse.rules.group_taste import Asked, Similar, Taste, refuse, song_played
from empiremuse.rules.radio_shuffle import Track
from empiremuse.utils.deezer_gate import DeezerDown
from empiremuse.utils.radio.lastfm_feed import LastFmBusy, LastFmMissing, LastFmUnavailable
from empiremuse.utils.turns import Turn
from tests.support.live_world import LiveWorld
from tests.support.player_world import BOT_ID
from tests.support.simulated_loop import simulated_run
from tests.support.taste_world import DeezerWorld, TasteWorld, artist_of, by, track

pytestmark = pytest.mark.critical

NAMES = [f"P{n}" for n in range(12)]


class CallWorld(TasteWorld, LiveWorld):
    """A call de verdade (quem está em qual) com o gosto dela."""

    def __init__(self, *args, people=(1, 2, 3), similar=None, **more):
        super().__init__(*args, people=people, similar={"Agora": NAMES} if similar is None else similar, **more)
        self.list = SimilarHome(self.pool)

    async def titles(self, user_id=1, guild_id=None):
        return [song.title for song in (await self.list.read(user_id, guild_id)).songs]


@pytest.mark.asyncio
async def test_the_eight_nearest_come_in_the_order_of_the_score_and_everyone_in_the_call_sees_the_same():
    world = CallWorld()

    mine, theirs = await asyncio.gather(world.list.read(1, None), world.list.read(2, 1))

    assert mine == theirs and mine.track is world.player.current
    assert [song.title for song in mine.songs] == NAMES[:8]
    assert world.asked == ["Agora"]  # duas pessoas, uma leitura
    assert mine.songs[0].source == "deezer" and mine.songs[0].cover_url and mine.provider == "last.fm"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scene",
    ["out of the call", "nothing playing", "live radio", "24h radio", "station", "stream", "secret link"],
)
async def test_without_a_song_that_may_be_told_nothing_is_asked(scene):
    world = CallWorld()
    player, user = world.player, 9 if scene == "out of the call" else 1
    if scene == "nothing playing":
        player.current = None
    elif scene == "stream":
        player.current.is_stream = True
    elif scene == "secret link":
        player.current.info["uri"] = "https://soundcloud.com/artista/musica/s-AbCdEf123"
    elif scene != "out of the call":
        setattr(player, {"live radio": "radio_mode", "24h radio": "radio_id", "station": "station"}[scene], NS())

    assert await world.list.read(user, None) == NOTHING
    assert world.asked == [] and world.searched == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["song", "call", "same"])
async def test_the_song_that_changes_during_the_wait_is_not_answered_with_the_old_list(change):
    world = CallWorld()
    world.gate.clear()
    asking = asyncio.create_task(world.list.read(1, None))
    await asyncio.sleep(0)
    if change == "song":
        world.player.current = track("Outra")
    elif change == "call":
        world.leave(1)
    world.gate.set()

    assert ((await asking) == NOTHING) is (change != "same")


@pytest.mark.asyncio
async def test_the_queue_the_ready_song_the_refused_and_the_played_stay_out_and_the_memory_keeps_them():
    world = CallWorld(queue=[track("P0"), *(track(f"fila {n}") for n in range(4)), track("P5")])
    world.player.queue_autoplay.append(track("P1", BOT_ID))
    names = {n: Track(artist_of(n), n) for n in ("P2", "P3")}
    world.player.taste = song_played(refuse(Taste(), names["P2"]), names["P3"], None)

    assert await world.titles() == ["P4", "P5", "P6", "P7", "P8", "P9", "P10"][:5]  # P5 é a sexta da fila

    world.player.queue.clear()
    assert "P0" in await world.titles() and world.asked == ["Agora"]


@pytest.mark.asyncio
async def test_a_song_that_enters_the_queue_during_the_wait_stays_out():
    world, find = CallWorld(), CallWorld._find

    async def queued(wanted, turn, wait_s):
        if not world.player.queue:
            world.player.queue.append(track("P0"))
        return await find(world, wanted, turn, wait_s)

    world.pool.deezer_songs.find = queued

    assert await world.titles() == NAMES[1:8]


@pytest.mark.asyncio
async def test_what_is_near_a_refused_song_goes_down():
    names = {name: Track(artist_of(name), name) for name in ("Recusada", "Agora")}
    world = CallWorld(similar={"Agora": NAMES, "Recusada": ["P0", *(f"x{n}" for n in range(4))]})
    await world.pool.similar_songs.read(names["Recusada"], Turn.AUTOPLAY, 0)
    assert (await world.titles())[0] == "P0"

    world.player.taste = refuse(Taste(), names["Recusada"])
    assert "P0" not in await world.titles()


@pytest.mark.asyncio
async def test_two_names_of_the_same_song_are_one():
    world, find = CallWorld(), CallWorld._find

    async def same(wanted, turn, wait_s):
        found = await find(world, wanted, turn, wait_s)
        return found._replace(id="igual") if wanted.title in ("P0", "P5") else found

    world.pool.deezer_songs.find = same
    titles = await world.titles()

    assert len(titles) == 8 and "P0" in titles and "P5" not in titles


@pytest.mark.parametrize("trouble", ["down", "slow"])
def test_the_list_of_another_request_that_does_not_come_only_leaves_the_order(trouble):
    async def scene():
        world, similar = CallWorld(), CallWorld._similar_tracks

        async def lists(asked, turn, wait_s):
            if asked.title == "Pedida":
                if trouble == "down":
                    raise LastFmUnavailable
                await asyncio.Event().wait()
            return await similar(world, asked, turn, wait_s)

        world.feed.similar_tracks = lists
        world.player.taste = Taste(asked=(Asked(Track(artist_of("Pedida"), "Pedida"), 2),))
        return await world.titles()

    assert simulated_run(scene()) == NAMES[:8]


@pytest.mark.asyncio
async def test_the_requests_of_the_others_change_the_order_but_not_what_is_similar():
    world = CallWorld(similar={"Agora": NAMES, "Pedida": ["Alheia", "P5", *(f"x{n}" for n in range(6))]})
    world.player.taste = Taste(asked=(Asked(Track(artist_of("Pedida"), "Pedida"), 2),))

    titles = await world.titles()

    assert titles[0] == "P5" and "Alheia" not in titles and "x0" not in titles


@pytest.mark.asyncio
async def test_two_of_an_artist_at_most_and_a_song_deezer_does_not_have_gives_its_place():
    world = CallWorld(missing=["B0"])
    rows = [("Mesma", "A0"), ("Mesma", "A1"), ("Mesma", "A2"), ("Outra", "B0"), *((f"D{n}", f"D{n}") for n in range(9))]

    async def similar_tracks(asked, turn, wait_s):
        return [Similar(Track(artist, title), 1 - n / 100, 1000 - n) for n, (artist, title) in enumerate(rows)]

    world.feed.similar_tracks = similar_tracks

    titles = await world.titles()

    assert len(titles) == 8 and titles[:3] == ["A0", "A1", "D0"] and not {"A2", "B0"} & set(titles)


class DeezerCall(DeezerWorld, LiveWorld):
    """A call em que o Last.fm não ajuda: "Banda" toca, e a rádio dela tem ``rows``."""

    def __init__(self, rows=None, **more):
        rows = [(f"Banda {n}", f"D{n}", 1000 - n) for n in range(20)] if rows is None else rows
        super().__init__({"Banda": rows}, people=(1, 2), **more)
        self.list = SimilarHome(self.pool)
        self.player.current = by("Banda", "Agora", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [LastFmUnavailable(), LastFmBusy(), LastFmMissing()], ids=["down", "busy", "no_key"])
async def test_without_last_fm_the_list_is_the_one_of_deezer_and_the_cards_ask_nothing(error):
    world = DeezerCall()
    world.lastfm = error

    found = await world.list.read(1, None)

    assert found.provider == "deezer" and [song.title for song in found.songs] == [f"D{n}" for n in range(8)]
    assert world.asked_paths == ["search", "artist/1/radio"]


@pytest.mark.asyncio
async def test_a_refused_song_of_the_same_artist_does_not_empty_the_list():
    world = DeezerCall()
    world.player.taste = refuse(Taste(), Track("Banda", "Recusada"))

    assert len((await world.list.read(1, None)).songs) == 8


@pytest.mark.asyncio
async def test_only_with_both_sources_down_it_is_a_failure_and_the_log_has_no_names(caplog):
    world = DeezerCall()
    world.deezer = TimeoutError("Banda")
    with caplog.at_level(logging.DEBUG), pytest.raises(DiscoverUnavailable):
        await world.list.read(1, None)

    assert "Banda" not in caplog.text and "Agora" not in caplog.text


def test_a_last_fm_that_hangs_leaves_time_for_deezer():
    async def scene():
        world = DeezerCall()

        async def hangs(asked, turn, wait_s):
            await asyncio.Event().wait()

        world.feed.similar_tracks = hangs
        world.player.taste = Taste(asked=(Asked(Track("Banda", "Pedida"), 2),))
        return await world.list.read(1, None), asyncio.get_running_loop().time()

    found, took = simulated_run(scene())
    assert len(found.songs) == 8 and found.provider == "deezer" and took < TOTAL_S


@pytest.mark.asyncio
async def test_a_new_song_stops_the_reading_of_the_old_one_and_each_player_has_one():
    """T-1127, M2: as leituras de quem trocava de música sem parar se somavam."""
    world, reading = CallWorld(), []

    async def find(wanted, turn, wait_s):
        reading.append(wanted.title)
        try:
            await asyncio.Event().wait()
        finally:
            reading.remove(wanted.title)

    world.pool.deezer_songs.find = find
    world.similar = {f"M{n}": [f"M{n} {k}" for k in range(12)] for n in range(5)}
    asking = []
    for n in range(5):
        world.player.current = track(f"M{n}")
        asking += [asyncio.create_task(world.list.read(person, None)) for person in (1, 2)]
        for _ in range(20):
            await asyncio.sleep(0)
        assert sorted(reading) == [f"M{n} {k}" for k in range(4)]

    assert [task.result() for task in asking[:8]] == [NOTHING] * 8
    for task in asking[8:]:
        task.cancel()


@pytest.mark.asyncio
async def test_the_search_stops_when_the_song_changes_even_if_nobody_asks_again():
    world, asked = CallWorld(), []

    async def changes(wanted, turn, wait_s):
        asked.append(wanted)
        world.player.current = track("Outra")

    world.pool.deezer_songs.find = changes

    assert await world.list.read(1, None) == NOTHING and len(asked) == 4  # só a leva que já estava no ar


@pytest.mark.asyncio
async def test_an_answer_makes_sixteen_searches_at_most():
    names = [f"N{n}" for n in range(30)]
    world = CallWorld(similar={"Agora": names}, missing=names)

    assert await world.titles() == [] and len(world.searched) == SEARCHES

    world.pool.deezer_songs.known = lambda name: name.title == "N20" or None
    world.missing.discard("N20")
    assert await world.titles() == ["N20"]  # a que já está na memória não conta


@pytest.mark.asyncio
@pytest.mark.parametrize(("answered", "ends"), [(4, "list"), (3, "failure")])
async def test_deezer_that_stops_in_the_middle_is_an_answer_from_four_songs_on(answered, ends):
    world, find, refused = CallWorld(), CallWorld._find, []

    async def stops(wanted, turn, wait_s):
        if len(world.searched) >= answered:
            refused.append(wanted)
            raise DeezerDown
        return await find(world, wanted, turn, wait_s)

    world.pool.deezer_songs.find = stops
    if ends == "list":
        assert await world.titles() == NAMES[:4]
    else:
        with pytest.raises(DiscoverUnavailable):
            await world.titles()
    assert len(refused) <= 5  # sem resposta nenhuma numa leva, as outras não são tentadas


@pytest.mark.asyncio
async def test_few_similar_songs_are_a_short_list_and_not_a_failure():
    assert await CallWorld(similar={"Agora": ["P0", "P1"]}).titles() == ["P0", "P1"]
    assert await CallWorld(similar={}).titles() == []


@pytest.mark.parametrize("ready", [4, 3])
def test_when_the_ten_seconds_end_four_songs_are_the_answer(ready):
    async def scene():
        world, find = CallWorld(), CallWorld._find

        async def hangs(wanted, turn, wait_s):
            if int(wanted.title[1:]) >= ready:
                await asyncio.Event().wait()
            return await find(world, wanted, turn, wait_s)

        world.pool.deezer_songs.find = hangs
        try:
            return await world.titles(), asyncio.get_running_loop().time()
        except DiscoverUnavailable:
            return "failure", asyncio.get_running_loop().time()

    found, took = simulated_run(scene())
    assert found == (NAMES[:4] if ready == 4 else "failure") and took == TOTAL_S
