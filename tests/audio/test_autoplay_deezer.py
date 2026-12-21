"""O autoplay sem o Last.fm (T-1135): as listas do Deezer, com a porta, a memória, a regra e o player de verdade. Só a resposta do Deezer é um dublê."""

from collections import deque

import pytest

from empiremuse.utils.music.models.next_song import song_of
from tests.support.player_world import BOT_ID
from tests.support.taste_world import DeezerWorld, by

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

ANA, BIA = 1, 2


def scene(name, artists=20, songs=2, mark=""):
    """A rádio de um artista de uma cena: músicas de vários dela, da mais para a menos conhecida."""
    return [(f"{name} {a}", f"{name} {a}-{n}{mark}", 1000 - a * 10 - n) for n in range(songs) for a in range(artists)]


def scenes(**marks):
    """Um mundo de cenas que não se tocam: a rádio de qualquer artista é a da cena dele."""
    return {f"{name} {a}": scene(name, mark=mark) for name, mark in marks.items() for a in range(20)}


async def test_two_people_of_two_tastes_are_both_heard_to_the_end():
    world = DeezerWorld(scenes(Metal="", Pop=""))
    await world.asks(BIA, "Pop 0", "Da Bia")
    await world.asks(ANA, "Metal 0", "Da Ana")

    heard = [await world.next() for _ in range(15)]

    tastes = [artist.split()[0] for artist, _ in heard]
    assert len(set(heard)) == 15 and min(tastes.count("Metal"), tastes.count("Pop")) >= 4, tastes
    assert len(set(tastes[-6:])) == 2


async def test_who_asks_for_sertanejo_hears_sertanejo():
    """T-1135: a lista é quase toda "(Ao Vivo)"; antes só tocava o rock da outra pessoa."""
    world = DeezerWorld(scenes(Sertanejo=" (Ao Vivo)", Rock=""))
    await world.asks(BIA, "Rock 0", "Pedido")
    await world.asks(ANA, "Sertanejo 0", "Infiel")

    heard = [(await world.next())[0].split()[0] for _ in range(15)]

    assert heard.count("Sertanejo") >= 4 and heard.count("Rock") >= 4, heard


async def test_the_least_known_half_waits_and_comes_before_a_song_returns():
    songs = [(f"Artista {n}", f"M{n}", 100 - n) for n in range(12)]
    world = DeezerWorld({name: songs for name in ("Pedido", *(song[0] for song in songs))})
    await world.asks(ANA, "Pedido", "Pedida")

    heard = [int((await world.next())[1][1:]) for _ in range(11)]
    assert world.searched == []  # as listas bastaram: a reserva não foi chamada
    heard.append(int((await world.next())[1][1:]))

    assert set(heard[:6]) == set(range(6)) and set(heard) == set(range(12))


async def test_a_song_from_deezer_already_says_its_artist():
    world = DeezerWorld(scenes(Pop=""))
    request = by("Pop 0", "Pedido", ANA)
    request.info["extra"] = {"artist_id": 1}

    await world.plays(request)

    assert world.asked_paths == ["artist/1/radio"]


async def test_a_song_the_bot_chose_costs_one_call_at_most_and_a_request_two():
    world = DeezerWorld(scenes(Pop=""))
    await world.asks(ANA, "Pop 0", "Pedido", source="spotify")
    assert world.asked_paths == ["search", "artist/1/radio"]

    for _ in range(10):
        world.asked_paths.clear()
        await world.next()
        assert "search" not in world.asked_paths and len(world.asked_paths) <= 1


async def test_in_the_rest_of_deezer_the_lists_in_memory_go_on():
    world = DeezerWorld(scenes(Pop=""))
    await world.asks(ANA, "Pop 0", "Pedido")
    world.deezer = TimeoutError()

    heard = [await world.next() for _ in range(5)]

    assert len(set(heard)) == 5 and all(artist.startswith("Pop") for artist, _ in heard)


async def test_a_refusal_does_not_silence_the_list_of_the_request():
    """No Deezer a lista é do artista: a da música recusada e a do pedido podem ser a mesma, e uma não anula a outra."""
    world = DeezerWorld({"Pop 0": scene("Pop")})
    await world.asks(ANA, "Pop 0", "Pedido")
    await world.plays(by("Pop 0", "Do bot"))
    world.player.refuse_current()

    artist, _ = await world.next()

    assert artist.startswith("Pop") and artist != "Pop 0" and world.searched == []


async def test_the_reserve_starts_from_the_requests_even_after_they_left_the_history():
    """T-1134: a reserva partia da música do próprio bot e se afastava do pedido. ``played`` só guarda 20 músicas; o pedido vale mais que isso."""
    world = DeezerWorld({})
    world.player.played = deque(maxlen=20)  # como no player de verdade
    world.node = [f"Reserva {n}" for n in range(60)]
    await world.asks(BIA, "Bia", "Da Bia")
    await world.asks(ANA, "Ana", "Da Ana")
    for n in range(25):
        await world.plays(by(f"Bot {n}", f"Do bot {n}"))
    world.searched.clear()
    assert not {"Da Ana", "Da Bia"} & {track.info["title"] for track in world.player.played}

    await world.next()

    assert set(world.searched) == {"dzrec:Da Ana"}
    world.player.forget_person(ANA)
    assert [song_of(track).title for track in world.player.asked_tracks.values()] == ["Da Bia"]


async def test_the_reserve_asks_each_source_once_before_the_windows_shrink():
    world = DeezerWorld({})
    world.node = ["Repetida"]
    await world.asks(BIA, "Bia", "Da Bia")
    await world.asks(ANA, "Ana", "Da Ana")
    await world.plays(by("Artista de Repetida", "Repetida"))
    for n in range(13):
        await world.plays(by(f"Bot {n}", f"Do bot {n}", BOT_ID))
    world.searched.clear()
    world.player.renew_suggestion()
    await world.settle()

    assert world.ready() == ["Repetida"] and world.searched == [
        "dzrec:Da Ana",
        "dzsearch:Ana",
        "dzrec:Da Bia",
        "dzsearch:Bia",
    ]
