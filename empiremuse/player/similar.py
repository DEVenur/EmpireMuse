"""As "Parecidas com <música>" da home (contrato do player, I8b): sugestões a partir da música que toca na call.

Quem ouve é a **call**: a ordem é a nota do grupo (``rules/group_taste``), a mesma do autoplay, sem sorteio, então duas pessoas da mesma call veem a
mesma lista, e uma leitura só: quando a música muda, a da anterior para. O pedido nunca diz a música: ela sai da call de quem pede. Nada fica guardado por pessoa, servidor ou call; a memória é a das
parecidas e das buscas por nome, por música. Só sai daqui o nome da música que pode ser contada para fora (``song_of``).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from itertools import islice
from typing import Any, NamedTuple, Optional

from empiremuse.player.call import resolve_call
from empiremuse.player.discover import DiscoverUnavailable, deezer_item
from empiremuse.player.service import in_radio
from empiremuse.rules.group_taste import DEEZER, SimilarList, disliked, ranked, seeds
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import SongKey, artist_key, song_key
from empiremuse.rules.user_playlists import Item
from empiremuse.utils.deezer_gate import DeezerDown
from empiremuse.utils.music.deezer_song import DeezerSong
from empiremuse.utils.music.models.next_song import names_of, song_of
from empiremuse.utils.music.similar_songs import NOTHING as NO_LIST
from empiremuse.utils.music.similar_songs import SimilarUnavailable
from empiremuse.utils.turns import Turn

SONGS = 8
ENOUGH = 4  # com estas, o fim do prazo ainda é uma resposta
PER_ARTIST = 2
AT_ONCE = 4
SEARCHES = 16  # por resposta; uma música que já está na memória não conta
QUEUE_NEXT = 5
TOTAL_S = 10.0
TURN_WAIT_S = 3.0  # em cada fonte: o Last.fm cheio ou lento ainda deixa tempo para o Deezer
OTHERS_S = 4.0  # as listas dos pedidos das outras pessoas só ordenam: não gastam o prazo todo


class Seed(NamedTuple):
    """A música da call de que as sugestões partem."""

    player: Any
    track: Any
    song: Track

    def same(self, other: Optional[Seed]) -> bool:
        return other is not None and other.track.unique_id == self.track.unique_id  # em outra call é outra faixa


class Section(NamedTuple):
    track: Any  # ``None``: não há de que partir
    songs: tuple[Item, ...]
    provider: str = DEEZER  # de onde veio a lista de ``track``


NOTHING = Section(None, ())


def _left_out(seed: Seed) -> set[SongKey]:
    """O que não se sugere: a de agora, as próximas, a pronta do autoplay, o que a call recusou e as últimas 50."""
    player = seed.player
    coming = map(names_of, (*islice(player.queue, QUEUE_NEXT), *player.queue_autoplay))
    songs = (seed.song, *player.taste.recent, *(names for names in coming if names is not None))
    return {*player.taste.gone, *map(song_key, songs)}


class _Search:
    """As buscas no Deezer de uma resposta, na ordem da nota; o que foi achado fica aqui se o prazo acaba no meio."""

    def __init__(self, songs: Any) -> None:
        self._songs = songs
        self._names: Sequence[Track] = ()
        self._left = SEARCHES
        self._found: dict[int, DeezerSong] = {}  # pelo lugar na ordem
        self.failed = False

    def found(self, out: set[SongKey]) -> tuple[Item, ...]:
        kept = {song.id: song for place, song in sorted(self._found.items()) if song_key(self._names[place]) not in out}
        return tuple(map(deezer_item, kept.values()))

    async def run(self, names: Sequence[Track], playing: Callable[[], bool]) -> None:
        """``playing``: a música de partida ainda toca; sem ela a resposta não serve a ninguém."""
        self._names = names
        left = list(range(len(names)))
        while playing() and (batch := self._next(left)):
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
            name = self._names[place]
            if artists[artist := artist_key(name.artist)] >= PER_ARTIST:
                continue
            if self._songs.known(name) is None:
                if not self._left:
                    continue
                self._left -= 1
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


class _Reading:
    """A leitura de uma música da call, para todos que a pedem ao mesmo tempo."""

    def __init__(self, seed: Seed, songs: Any) -> None:
        self.seed, self.search = seed, _Search(songs)
        self.provider: Optional[str] = None  # ``None``: nenhuma fonte deu a lista
        self.late = False
        self.task: Optional[asyncio.Task[None]] = None

    @property
    def failed(self) -> bool:
        return self.provider is None or self.late or self.search.failed


class SimilarHome:
    def __init__(self, pool: Any) -> None:
        self._pool = pool
        self._readings: dict[Any, _Reading] = {}  # uma por player

    async def read(self, user_id: int, guild_id: Optional[int]) -> Section:
        """As parecidas com a música da call de ``user_id``. ``guild_id``: o servidor da Activity."""
        seed = self._seed(user_id, guild_id)
        if seed is None:
            return NOTHING
        reading = self._reading(seed)
        assert reading.task is not None
        await asyncio.wait({reading.task})  # quem desiste de esperar não para a leitura dos outros
        if reading.task.cancelled() or not seed.same(self._seed(user_id, guild_id)):
            return NOTHING
        reading.task.result()
        songs = reading.search.found(_left_out(seed))  # a fila pode ter mudado na espera
        if len(songs) < ENOUGH and reading.failed:
            raise DiscoverUnavailable
        return Section(seed.track, songs, reading.provider or DEEZER)

    def _reading(self, seed: Seed) -> _Reading:
        """A que está em curso para esta música, ou uma nova no lugar da que estava."""
        player = seed.player
        if (last := self._readings.get(player)) is not None and last.task is not None:
            if seed.same(last.seed):
                return last
            last.task.cancel()
        reading = self._readings[player] = _Reading(seed, self._pool.deezer_songs)
        reading.task = asyncio.create_task(self._fill(reading))
        return reading

    async def _fill(self, reading: _Reading) -> None:
        seed = reading.seed
        try:
            async with asyncio.timeout(TOTAL_S):
                reading.provider, names = await self._names(seed)
                await reading.search.run(names, lambda: seed.player.current is seed.track)
        except TimeoutError:
            reading.late = True
        except SimilarUnavailable:
            pass  # ``provider`` fica vazio
        finally:
            if self._readings.get(seed.player) is reading:
                del self._readings[seed.player]

    def _seed(self, user_id: int, guild_id: Optional[int]) -> Optional[Seed]:
        call = resolve_call(self._pool, user_id, guild_id)
        if isinstance(call, str):
            return None
        player = call.player
        if in_radio(player) or player.station is not None or getattr(player, "radio_id", None) is not None:
            return None
        song = song_of(player.current)
        return None if song is None else Seed(player, player.current, song)

    async def _names(self, seed: Seed) -> tuple[str, list[Track]]:
        """De onde veio a lista da própria música, e as músicas dela na ordem da nota do grupo."""
        taste, similar = seed.player.taste, self._pool.similar_songs
        sources = seeds(seed.song, taste, seed.player.people_here())
        lists = await self._lists(seed, [source.song for source in sources])
        found = lists[song_key(seed.song)]
        own, out = {song_key(row.song) for row in found.songs}, _left_out(seed)
        # no Deezer a lista é do artista: a da recusada pode ser a de um pedido, e uma não anula a outra
        against = [known for song in disliked(taste) if (known := similar.known(song)) not in lists.values()]
        order = ranked(sources, lists, against)
        return found.provider, [name for name, _ in order if (key := song_key(name)) in own and key not in out]

    async def _lists(self, seed: Seed, songs: Sequence[Track]) -> Mapping[SongKey, SimilarList]:
        """A da música de agora tem que vir; as outras, que só ordenam, ficam de fora se falham ou demoram."""
        similar, now = self._pool.similar_songs, song_key(seed.song)

        async def other(song: Track) -> SimilarList:
            try:
                async with asyncio.timeout(OTHERS_S):
                    return await similar.read(song, Turn.SIMILAR, TURN_WAIT_S)
            except SimilarUnavailable, TimeoutError:
                return NO_LIST

        others = [song for song in songs if song_key(song) != now]
        # juntas: com o Last.fm lento, uma depois da outra gastariam o prazo todo antes das capas
        async with asyncio.TaskGroup() as group:
            own = group.create_task(self._own(seed))
            rows = [group.create_task(other(song)) for song in others]
        if (found := own.result()) is None:
            raise SimilarUnavailable
        return {now: found, **{song_key(song): row.result() for song, row in zip(others, rows, strict=True)}}

    async def _own(self, seed: Seed) -> Optional[SimilarList]:
        try:
            return await self._pool.similar_songs.read(seed.song, Turn.SIMILAR, TURN_WAIT_S)
        except SimilarUnavailable:
            return None
