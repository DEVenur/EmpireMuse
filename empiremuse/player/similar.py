"""As "Parecidas com <música>" da home (contrato do player, I8b): sugestões a partir da música que toca na call.

Quem ouve é a **call**: a ordem é a nota do grupo (``rules/group_taste``), a mesma do autoplay, sem sorteio, então duas pessoas da mesma call veem a
mesma lista. O pedido nunca diz a música: ela sai da call de quem pede. Nada fica guardado por pessoa, servidor ou call; a memória é a das
parecidas e das buscas por nome, por música. Só sai daqui o nome da música que pode ser contada para fora (``song_of``).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from itertools import islice
from typing import Any, NamedTuple, Optional

from empiremuse.player.call import resolve_call
from empiremuse.player.discover import DiscoverUnavailable, deezer_item
from empiremuse.player.service import in_radio
from empiremuse.rules.group_taste import Similar, disliked, ranked, seeds
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import SongKey, artist_key, song_key
from empiremuse.rules.user_playlists import Item
from empiremuse.utils.music.deezer_song import DeezerDown, DeezerSong
from empiremuse.utils.music.models.next_song import names_of, song_of
from empiremuse.utils.radio.lastfm_feed import LastFmUnavailable
from empiremuse.utils.turns import Turn

SONGS = 8
ENOUGH = 4  # com estas, o fim do prazo ainda é uma resposta
PER_ARTIST = 2
AT_ONCE = 4
QUEUE_NEXT = 5
TOTAL_S = 10.0
OTHERS_S = 4.0  # as listas dos pedidos das outras pessoas só ordenam: não gastam o prazo todo


class Seed(NamedTuple):
    """A música da call de que as sugestões partem."""

    player: Any
    track: Any
    song: Track

    def same(self, other: Optional[Seed]) -> bool:
        return other is not None and other.player is self.player and other.track.unique_id == self.track.unique_id


class Section(NamedTuple):
    track: Any  # ``None``: não há de que partir
    songs: tuple[Item, ...]


NOTHING = Section(None, ())


def _left_out(seed: Seed) -> set[SongKey]:
    """O que não se sugere: a de agora, as próximas, a pronta do autoplay, o que a call recusou e as últimas 50."""
    player = seed.player
    coming = map(names_of, (*islice(player.queue, QUEUE_NEXT), *player.queue_autoplay))
    songs = (seed.song, *player.taste.recent, *(names for names in coming if names is not None))
    return {*player.taste.gone, *map(song_key, songs)}


class _Search:
    """As buscas no Deezer de uma resposta, na ordem da nota; o que foi achado fica aqui se o prazo acaba no meio."""

    def __init__(self, songs: Any, names: Sequence[Track]) -> None:
        self._songs, self._names = songs, names
        self._found: dict[int, DeezerSong] = {}  # pelo lugar na ordem
        self.failed = False

    def found(self, out: set[SongKey]) -> tuple[Item, ...]:
        kept = {song.id: song for place, song in sorted(self._found.items()) if song_key(self._names[place]) not in out}
        return tuple(map(deezer_item, kept.values()))

    async def run(self) -> None:
        left = list(range(len(self._names)))
        while batch := self._next(left):
            left = [place for place in left if place not in batch]
            if not any(await asyncio.gather(*map(self._find, batch))):
                return  # nenhuma foi respondida: o Deezer está fora

    def _next(self, left: Sequence[int]) -> list[int]:
        """As próximas buscas: no máximo as que faltam, e duas de um artista contando as achadas."""
        artists = Counter(artist_key(self._names[place].artist) for place in self._found)
        batch: list[int] = []
        for place in left:
            if len(batch) == min(AT_ONCE, SONGS - len(self._found)):
                break
            if artists[artist := artist_key(self._names[place].artist)] < PER_ARTIST:
                artists[artist] += 1
                batch.append(place)
        return batch

    async def _find(self, place: int) -> bool:
        try:
            song = await self._songs.find(self._names[place], Turn.SIMILAR, TOTAL_S)
        except DeezerDown:
            self.failed = True
            return False
        if song is not None and all(song.id != other.id for other in self._found.values()):
            self._found[place] = song
        return True


class SimilarList:
    def __init__(self, pool: Any) -> None:
        self._pool = pool

    @property
    def configured(self) -> bool:
        return bool(self._pool.similar_songs.configured)

    async def read(self, user_id: int, guild_id: Optional[int]) -> Section:
        """As parecidas com a música da call de ``user_id``. ``guild_id``: o servidor da Activity."""
        seed = self._seed(user_id, guild_id)
        if seed is None:
            return NOTHING
        search: Optional[_Search] = None
        late = False
        try:
            async with asyncio.timeout(TOTAL_S):
                search = _Search(self._pool.deezer_songs, await self._names(seed))
                await search.run()
        except TimeoutError:
            late = True
        except LastFmUnavailable:
            raise DiscoverUnavailable from None
        now = self._seed(user_id, guild_id)
        if not seed.same(now):
            return NOTHING
        songs = search.found(_left_out(seed)) if search is not None else ()  # a fila pode ter mudado na espera
        if len(songs) < ENOUGH and (late or search is None or search.failed):
            raise DiscoverUnavailable
        return Section(seed.track, songs)

    def _seed(self, user_id: int, guild_id: Optional[int]) -> Optional[Seed]:
        call = resolve_call(self._pool, user_id, guild_id)
        if isinstance(call, str):
            return None
        player = call.player
        if in_radio(player) or player.station is not None or getattr(player, "radio_id", None) is not None:
            return None
        song = song_of(player.current)
        return None if song is None else Seed(player, player.current, song)

    async def _names(self, seed: Seed) -> list[Track]:
        """As da lista da própria música, na ordem da nota do grupo."""
        taste, similar = seed.player.taste, self._pool.similar_songs
        sources = seeds(seed.song, taste, seed.player.people_here())
        lists = await self._lists(seed, [source.song for source in sources])
        own, out = {song_key(row.song) for row in lists[song_key(seed.song)]}, _left_out(seed)
        order = ranked(sources, lists, map(similar.known, disliked(taste)))
        return [name for name, _ in order if (key := song_key(name)) in own and key not in out]

    async def _lists(self, seed: Seed, songs: Sequence[Track]) -> Mapping[SongKey, Sequence[Similar]]:
        """A da música de agora tem que vir; as outras, que só ordenam, ficam de fora se falham ou demoram."""
        similar, now = self._pool.similar_songs, song_key(seed.song)

        async def other(song: Track) -> Sequence[Similar]:
            try:
                async with asyncio.timeout(OTHERS_S):
                    return await similar.read(song, Turn.SIMILAR, OTHERS_S)
            except LastFmUnavailable, TimeoutError:
                return ()

        others = [song for song in songs if song_key(song) != now]
        own = await similar.read(seed.song, Turn.SIMILAR, TOTAL_S)
        rows = await asyncio.gather(*map(other, others))
        return {now: own, **{song_key(song): found for song, found in zip(others, rows, strict=True)}}
