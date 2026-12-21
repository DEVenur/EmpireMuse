"""Os hits da rádio personalizada: a popularidade decide quem entra no pool e pesa no sorteio (gerador com semente, sem rede nem relógio)."""

import random
from collections import Counter

import pytest

from empiremuse.rules.radio_hits import Hit, artist_key, build_hits, of_genre, popularity_weights
from empiremuse.rules.radio_shuffle import Track, next_pick, remember, track_key

pytestmark = pytest.mark.critical


def titles(hits, **kw):
    return [t.title for t in build_hits(hits, kw.pop("per_artist", 6), kw.pop("limit", 150), **kw)]


def songs(*pairs):
    return [Hit(1, "A", title, score) for title, score in pairs]


class TestPool:
    def test_only_the_biggest_enter_in_order_of_popularity(self):
        hits = [Hit(a, f"A{a}", f"{a}-{n}", 1000 - 100 * a - n) for a in range(5) for n in range(30)]

        pool = build_hits(reversed(hits), 6, 20)

        assert pool[0] == Track("A0", "0-0") and len(pool) == 20
        assert Counter(t.artist for t in pool) == {"A0": 6, "A1": 6, "A2": 6, "A3": 2}
        assert max(int(t.title.split("-")[1]) for t in pool) == 5

    @pytest.mark.parametrize(
        "title",
        [
            "All I Want for Christmas Is You",
            "Noite Feliz (Ao Vivo)",
            "Bohemian Rhapsody (Karaoke Version)",
            "Blinding Lights (Remix)",
            "Sahara (Slowed + Reverb)",
            "Someone Like You (Piano Cover)",
            "Bitter Sweet Symphony - Instrumental",
            "Santa Tell Me",
            "santa doesn’t know you like i do",
            "Hark! The Herald Angels Sing / Gloria (In Excelsis Deo)",
        ],
    )
    def test_what_a_radio_does_not_play_stays_out(self, title):
        assert titles(songs((title, 9), ("Hit", 1))) == ["Hit"]

    @pytest.mark.parametrize(
        "title",
        ["Mixed Nuts", "Lullaby", "Tribute", "Mala Santa", "Santa Clara Clareou", "Eu Não Sou Santa"],
    )
    def test_a_word_that_is_the_name_of_the_song_does_not_drop_it(self, title):
        assert titles(songs((title, 9))) == [title]

    @pytest.mark.parametrize(
        ("title", "accepts"), [("Pot-Pourri: Sozinho / Volta", "medley"), ("DRESS! (Slowed + Reverb)", "slowed")]
    )
    def test_medley_and_slowed_play_only_in_the_genres_that_accept_them(self, title, accepts):
        other = {"medley": "slowed", "slowed": "medley"}[accepts]

        assert titles(songs((title, 9))) == titles(songs((title, 9)), accepts={other}) == []
        assert titles(songs((title, 9)), accepts={accepts}) == [title]

    def test_the_original_wins_over_the_slowed_one_where_both_may_play(self):
        assert titles(songs(("DRESS! (Slowed)", 9), ("DRESS!", 1)), accepts={"slowed"}) == ["DRESS!"]

    def test_one_recording_per_song_the_original_with_the_popularity_of_the_song(self):
        hits = songs(("Every Breath You Take (Live)", 900), ("Outra", 500), ("Every Breath You Take", 300))

        assert titles(hits) == ["Every Breath You Take", "Outra"]

    @pytest.mark.parametrize("live", ["Ao Vivo", "En Vivo"])
    def test_the_original_wins_over_the_local_live_recording(self, live):
        assert titles(songs((f"Música ({live})", 900), ("Música", 300))) == ["Música"]

    def test_part_one_and_part_two_are_two_songs(self):
        hits = songs(("The Wall (Part 2)", 9), ("The Wall (Part 2) (Live)", 5), ("The Wall (Part 1)", 1))

        assert titles(hits) == ["The Wall (Part 2)", "The Wall (Part 1)"]

    @pytest.mark.parametrize(
        ("title", "shown"),
        [
            ("Enter Sandman (Remastered 2021)", "Enter Sandman"),
            ("Time - 2011 Remaster", "Time"),
            ("Headlines (Explicit Version)", "Headlines"),
            ("Titanium (feat. Sia)", "Titanium"),
            ("Evidências (part. Chitãozinho)", "Evidências"),  # "part." é a participação
            ("Cadeira Cativa (Ao Vivo)", "Cadeira Cativa (Ao Vivo)"),  # a gravação que é o sucesso
            ("(I Can't Get No) Satisfaction", "(I Can't Get No) Satisfaction"),
        ],
    )
    def test_the_title_loses_only_what_does_not_change_the_song(self, title, shown):
        assert titles(songs((title, 1))) == [shown]

    def test_a_dash_that_is_not_a_recording_is_another_song(self):
        assert len(titles(songs(("MONTAGEM - PR FUNK", 2), ("MONTAGEM - TOMA", 1)))) == 2

    def test_a_skipped_song_stays_out_in_any_recording(self):
        assert titles(songs(("Hung Up (Radio Edit)", 9), ("Vogue", 1)), skip=("Hung Up",)) == ["Vogue"]


class TestGenre:
    CHART = [Hit(1, "Da casa", "a", 3), Hit(2, "De outro gênero", "b", 2), Hit(3, "Novo", "c", 1)]

    def test_an_open_chart_lets_newcomers_in_and_keeps_the_neighbours_out(self):
        assert [h.artist_id for h in of_genre(self.CHART, {1}, {1, 2})] == [
            1,
            3,
        ]  # o da casa vale mesmo se também é do vizinho

    def test_a_closed_chart_takes_only_who_is_known(self):
        assert [h.artist_id for h in of_genre(self.CHART, {1}, None)] == [1]


class TestDraw:
    def test_the_biggest_play_more_without_breaking_the_windows(self):
        pool = [Track(f"Artista {n % 30}", f"Faixa {n}") for n in range(150)]
        weights, rng, history, played = popularity_weights(pool), random.Random(1099), [], Counter()

        for _ in range(6000):
            pick = next_pick(pool, history, rng, weights)
            assert pick not in history[-50:] and pick.artist not in [t.artist for t in history[-4:]]
            history = remember(history, pick)
            played[pick] += 1

        first, last = (sum(played[t] for t in part) for part in (pool[:30], pool[-30:]))
        assert first > 2 * last and len(played) == 150  # pesa, e nenhuma some

    def test_only_weightless_tracks_left_still_give_one(self):
        a, b = Track("A", "1"), Track("B", "2")

        assert next_pick([a, b], [a], random.Random(1), {track_key(a): 1.0, track_key(b): 0.0}) == b

    def test_the_weight_falls_from_four_to_one(self):
        assert list(popularity_weights([Track("A", "1"), Track("A", "2"), Track("A", "3")]).values()) == [4.0, 2.5, 1.0]
        assert popularity_weights([Track("A", "1")]) == {("a", "1"): 4.0} and popularity_weights([]) == {}


@pytest.mark.parametrize(
    ("typed", "known"),
    [
        ("beatles", "The Beatles"),
        ("joao gomes", "João Gomes"),
        ("acdc", "AC/DC"),
        ("Zé Neto e Cristiano", "Zé Neto & Cristiano"),
        ("!!!", "!!!"),
    ],
)
def test_a_typed_artist_is_the_known_one(typed, known):
    assert artist_key(typed) == artist_key(known) != artist_key("Outro")
