"""O gosto da call: quem conta, quanto pesa, o que sai e o sorteio (regra pura, gerador com semente)."""

import random
from collections import Counter

import pytest

from empiremuse.rules.group_taste import (
    DEEZER_UNHEARD,
    WINDOWS,
    Similar,
    SimilarList,
    Taste,
    disliked,
    drop_song,
    forget_person,
    group_of,
    open_songs,
    pick,
    ranked,
    refuse,
    seeds,
    song_played,
)
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import song_key

pytestmark = pytest.mark.critical

ANA, BIA, CAIO, DUDA, EVA = 1, 2, 3, 4, 5
NOW = Track("Agora", "Agora")


def song(name):
    return Track(f"Artista {name}", f"Música {name}")


def asked(*pairs, taste=Taste()):
    for user_id, name in pairs:
        taste = song_played(taste, song(name), user_id)
    return taste


def weights(found):
    return {seed.song.title.split()[-1]: round(seed.weight, 2) for seed in found}


def similar(*names, plays=100):
    """Uma lista do Last.fm em que a popularidade não decide nada: todas com o mesmo número de reproduções."""
    return SimilarList([Similar(song(name), match, plays) for name, match in names])


class TestSeeds:
    def test_twenty_requests_weigh_as_much_as_one(self):
        taste = asked((BIA, "b"), *((ANA, f"a{n}") for n in range(20)))

        assert weights(seeds(NOW, taste, {ANA, BIA})) == {"Agora": 1, "a19": 1.5, "b": 1.5}

    def test_the_song_now_weighs_more_when_a_person_asked_and_counts_once(self):
        taste = asked((ANA, "velha"), (BIA, "b"), (ANA, "nova"))

        assert weights(seeds(song("nova"), taste, {ANA, BIA})) == {"nova": 2, "b": 3}  # a velha de Ana não entra

    def test_only_the_four_who_asked_last_enter(self):
        taste = asked((ANA, "a"), (BIA, "b"), (CAIO, "c"), (DUDA, "d"), (EVA, "e"))

        assert set(weights(seeds(NOW, taste, {ANA, BIA, CAIO, DUDA, EVA}))) == {"Agora", "b", "c", "d", "e"}

    def test_who_left_stops_counting_unless_everybody_left(self):
        taste = asked((ANA, "a"), (BIA, "b"))

        assert weights(seeds(NOW, taste, {BIA, CAIO})) == {"Agora": 1, "b": 3}
        assert weights(seeds(NOW, taste, {CAIO})) == {"Agora": 1, "a": 1.5, "b": 1.5}

    def test_who_left_stays_out_while_the_one_who_asked_the_song_now_listens(self):
        taste = asked((ANA, "a"), (BIA, "agora"))

        assert weights(seeds(song("agora"), taste, {BIA})) == {"agora": 2}

    def test_a_song_of_the_bot_is_never_a_seed_of_the_group(self):
        taste = song_played(asked((ANA, "a")), song("do bot"), None)

        assert weights(seeds(NOW, taste, {ANA})) == {"Agora": 1, "a": 3}

    def test_a_refused_song_stops_being_a_seed_until_someone_asks_again(self):
        taste = refuse(asked((ANA, "a"), (BIA, "b")), song("b"))

        assert weights(seeds(song("b"), taste, {ANA, BIA})) == {"a": 3}
        assert weights(seeds(song("b"), song_played(taste, song("b"), BIA), {ANA, BIA})) == {"b": 2, "a": 3}

    def test_the_erased_person_leaves_no_trace(self):
        taste = forget_person(asked((ANA, "a"), (BIA, "b")), ANA)

        assert group_of(taste, {ANA, BIA}) == {BIA}


class TestScore:
    def order(self, taste, lists, now=NOW, here=(ANA, BIA)):
        found = ranked(seeds(now, taste, set(here)), {song_key(song(name)): rows for name, rows in lists.items()})
        return [scored.song.title.split()[-1] for scored in found]

    def test_a_song_near_two_people_wins(self):
        taste = asked((ANA, "a"), (BIA, "b"))

        lists = {
            "a": similar(("sóA", 1.0), ("dos dois", 0.8)),
            "b": similar(("sóB", 1.0), ("dos dois", 0.8)),
        }
        assert self.order(taste, lists)[0] == "dois"

    def test_the_popularity_counts_inside_the_list_so_a_small_country_does_not_lose(self):
        taste = asked((ANA, "mundo"), (BIA, "brasil"))
        world = [Similar(song(f"m{n}"), 1.0, 10_000_000 - n) for n in range(4)]
        brazil = [Similar(song(f"b{n}"), 1.0, 1_000 - n) for n in range(4)]

        found = self.order(taste, {"mundo": SimilarList(world), "brasil": SimilarList(brazil)})

        assert set(found[:2]) == {"m0", "b0"}
        assert not {"m3", "b3"} & set(found)  # o quarto menos tocado de cada lista sai

    def test_the_match_is_divided_by_the_highest_of_the_list(self):
        taste = asked((ANA, "a"), (BIA, "b"))
        lists = {"a": similar(("fraca", 0.1), ("a2", 0.05)), "b": similar(("forte", 1.0), ("b2", 0.5))}

        assert set(self.order(taste, lists)[:2]) == {"fraca", "forte"}

    @pytest.mark.parametrize(
        ("seed", "title", "enters"),
        [
            ("Evidências", "Canção (Ao Vivo)", False),
            ("Evidências (Ao Vivo)", "Canção (Ao Vivo)", True),
            ("Evidências", "Canção (Karaoke Version)", False),
            ("Evidências", "Canção (Nightcore)", False),
            ("Evidências", "Live Forever", True),  # o nome da música, não a gravação
        ],
    )
    def test_another_kind_of_recording_enters_only_when_the_seed_is_one(self, seed, title, enters):
        origin = Track("Dupla", seed)
        rows = [Similar(Track("Outra", title), 1.0, 100), *similar(("x", 0.1), ("y", 0.1), ("z", 0.1)).songs]

        found = ranked(seeds(origin, Taste(), None), {song_key(origin): SimilarList(rows)})

        assert (Track("Outra", title) in [scored.song for scored in found]) is enters

    @pytest.mark.parametrize(
        ("mark", "times", "enters"), [("Ao Vivo", 4, True), ("Ao Vivo", 3, False), ("Karaokê", 6, False)]
    )
    def test_the_recording_that_is_the_usual_one_of_a_list_enters(self, mark, times, enters):
        """T-1135: no sertanejo 30 de 39 são "(Ao Vivo)", e quem pedia sertanejo só ouvia rock."""
        titles = [f"M{n} ({mark})" if n < times else f"M{n}" for n in range(10)]
        rows = [Similar(Track(f"Dupla {n}", title), 1.0, 10) for n, title in enumerate(titles)]

        found = ranked(seeds(NOW, Taste(), None), {song_key(NOW): SimilarList(rows)}, unheard=True)

        assert len(found) == (10 if enters else 10 - times)

    def test_half_of_a_deezer_list_waits_until_songs_are_missing(self):
        rows = SimilarList([Similar(song(str(n)), 1.0, 100 - n) for n in range(8)], DEEZER_UNHEARD)
        sources, lists = seeds(NOW, Taste(), None), {song_key(NOW): rows}

        assert [scored.song for scored in ranked(sources, lists)] == [song(str(n)) for n in range(4)]
        assert len(ranked(sources, lists, unheard=True)) == 8

    def test_what_is_similar_to_a_refused_song_sinks(self):
        taste = asked((ANA, "a"))
        lists = {song_key(song("a")): similar(("perto", 1.0), ("longe", 0.9))}
        refused = [similar(("perto", 1.0), ("longe", 0.1))]

        assert [s.song for s in ranked(seeds(None, taste, None), lists, refused)][0] == song("longe")


class TestRefusals:
    def test_only_the_last_two_push_down_and_for_ten_songs(self):
        taste = Taste()
        for name in ("x", "y", "z"):
            taste = refuse(taste, song(name))
        assert disliked(taste) == [song("y"), song("z")]

        for n in range(10):
            assert disliked(taste)
            taste = song_played(taste, song(str(n)), None)
        assert disliked(taste) == []

    @pytest.mark.parametrize(("times", "back"), [(1, True), (2, False)])
    def test_the_artist_returns_after_ten_songs_the_first_time_only(self, times, back):
        other = Track("Artista x", "Outra dela")
        taste = Taste()
        for n in range(times):
            taste = refuse(taste, Track("Artista x", f"Recusada {n}"))

        for n in range(10):
            assert open_songs([other], taste, ()) == []
            taste = song_played(taste, song(str(n)), None)
        assert bool(open_songs([other], taste, ())) is back
        assert open_songs([Track("Artista x", "Recusada 0")], taste, ()) == []  # a música, nunca

    def test_the_memory_keeps_only_the_refusals_that_still_weigh(self):
        taste = Taste()
        for n in range(60):
            taste = song_played(refuse(taste, song(str(n))), song(f"depois {n}"), n)

        assert (len(taste.refused), len(taste.asked), len(taste.recent)) == (9, 30, 50)
        assert open_songs([song("0")], taste, (), None) == []  # a recusada, nunca

    def test_a_suggestion_taken_out_does_not_return_but_says_nothing_of_the_artist(self):
        taste = drop_song(Taste(), song("x"))

        assert open_songs([song("x"), Track("Artista x", "Outra dela")], taste, ()) == [
            Track("Artista x", "Outra dela")
        ]


class TestWindows:
    def test_a_song_of_the_last_fifty_and_an_artist_of_the_last_four_wait(self):
        taste = Taste()
        for n in range(50):
            taste = song_played(taste, song(str(n)), None)

        found = open_songs([song("0"), Track("Artista 46", "Nova"), Track("Artista 45", "Nova")], taste, ())

        assert found == [Track("Artista 45", "Nova")]

    def test_smaller_windows_open_the_oldest_and_none_starts_from_what_played_longest_ago(self):
        taste = Taste()
        for n in range(50):
            taste = song_played(taste, song(str(n)), None)

        played = [song("49"), song("30"), song("0")]

        assert [open_songs(played, taste, (), windows) for windows in WINDOWS] == [[], played[2:], played[1:]]
        assert open_songs([*played, song("nova")], taste, (), None) == [song("nova"), *reversed(played)]
        assert open_songs(played[:1], taste, {song_key(played[0])}, None) == []  # a da fila não abre nunca

    @pytest.mark.regression
    def test_a_song_without_artist_waits_like_the_one_that_played_with_artist(self):
        """PR 324 (CodeRabbit): a recomendação do SoundCloud vem sem artista e passava pela janela da mesma música que acabou de tocar."""
        taste = song_played(Taste(), Track("Djavan", "Oceano"), None)

        assert open_songs([Track("", "Oceano")], taste, ()) == []

    def test_without_windows_the_songs_of_one_artist_take_turns(self):
        first, second = Track("Dupla", "Primeira"), Track("Dupla", "Segunda")
        taste = song_played(song_played(Taste(), first, None), second, None)

        assert open_songs([second, first], taste, (), None) == [first, second]


class TestPick:
    def test_the_draw_is_by_weight_among_the_ten_best(self):
        lists = {song_key(NOW): SimilarList([Similar(song(str(n)), 1 - n / 100, 100) for n in range(30)])}
        found = ranked(seeds(NOW, Taste(), None), lists)
        rng = random.Random(7)

        drawn = Counter(pick(found, Taste(), (), rng) for _ in range(3000))

        assert set(drawn) == {scored.song for scored in found[:10]}
        assert drawn[found[0].song] > drawn[found[9].song]

    @pytest.mark.parametrize(("people", "stays"), [(True, True), (False, False)], ids=["requests", "none"])
    def test_thirty_songs_in_a_row_stay_near_the_requests(self, people, stays):
        """Num mundo em que todo estilo puxa mais forte para o vizinho: seguindo só a música de agora o bot vai embora; os pedidos seguram."""

        def style(track):
            return ord(track.title.split()[1][0]) - ord("a")

        def near(track):
            names = random.Random(track.title)
            home = [(f"{chr(97 + style(track))}{names.randrange(300)}", 0.7) for _ in range(20)]
            return similar(*home, *((f"{chr(98 + style(track))}{names.randrange(300)}", 1.0) for _ in range(10)))

        far = []
        for run in range(20):
            rng, taste, now = random.Random(run), Taste(), song("a1")
            if people:
                taste = asked((ANA, "a0"), (BIA, "a1"))
            for _ in range(30):
                sources = seeds(now, taste, {ANA, BIA})
                now = pick(ranked(sources, {song_key(s.song): near(s.song) for s in sources}), taste, (), rng)
                taste = song_played(taste, now, None)
            far.append(style(now))

        assert (max(far) <= 3) is stays, far


@pytest.mark.regression
def test_artistless_last_resort_uses_the_latest_play_of_each_title():
    taste = Taste(recent=(Track("One", "Alpha"), Track("Two", "Beta"), Track("Three", "Alpha")))
    songs = [Track("", name) for name in ("Alpha", "Beta", "Gamma")]
    assert open_songs(songs, taste, (), None) == list(reversed(songs))


@pytest.mark.regression
@pytest.mark.parametrize(("size", "admitted"), [(3, True), (4, False)])
def test_one_live_recording_is_usual_at_exactly_one_third(size, admitted):
    from empiremuse.rules.group_taste import usual_marks

    songs = [song(str(n)) for n in range(size - 1)] + [Track("Artist", "Title (Ao Vivo)")]
    assert bool(usual_marks(songs)) is admitted
