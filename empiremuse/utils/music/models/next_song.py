# -*- coding: utf-8 -*-
"""A próxima música do autoplay: pelo gosto da call (``rules/group_taste``), e pela reserva quando o Last.fm não ajuda.

O autoplay não para enquanto há o que escolher. Uma música recusada nunca volta; o artista dela volta só como último recurso, quando não sobra mais
nada. ``_starts`` é o único lugar que decide de onde a busca parte, para o gosto e para a reserva. Do Last.fm e do Deezer, qualquer falha daqui vai ao log só pelo tipo (o endereço leva a chave, e os nomes dizem o
que a call ouve) e a escolha segue para a reserva, que são os caminhos de antes a partir da música de agora.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Iterable
from typing import Any, NamedTuple

import empiremuse.wavelink as wavelink
from empiremuse.rules.group_taste import (
    NOW_CHOSEN_WEIGHT,
    Seed,
    Similar,
    Taste,
    disliked,
    forgive_artists,
    open_songs,
    pick,
    ranked,
    seeds,
)
from empiremuse.rules.radio_shuffle import Track
from empiremuse.rules.song_names import SongKey, read_names, recording_marks, song_key
from empiremuse.rules.track_counts import public_link
from empiremuse.utils.music.converters import fix_characters, md_link
from empiremuse.utils.music.deezer_song import DeezerDown, DeezerSong, read_song
from empiremuse.utils.music.live_mark import is_live
from empiremuse.utils.music.models.helpers import logger, providers_dict
from empiremuse.utils.music.models.tracks import LavalinkPlaylist, LavalinkTrack, PartialTrack
from empiremuse.utils.radio.lastfm_feed import LastFmUnavailable
from empiremuse.utils.turns import Turn

TURN_WAIT_S = 5.0  # quanto o autoplay espera a vez no Last.fm e no Deezer
TRIES = 3  # nomes que o Deezer pode não ter antes da reserva
BY_NAME = "last.fm"  # a fonte de uma faixa que só tem nome: o nó procura o áudio
SOURCE_S = 15  # uma fonte da reserva que não responde não prende o player
SPOTIFY_RESULTS = 10
STARTS = 3  # músicas, cada uma de um artista, de que a reserva parte antes do último recurso


class Choice(NamedTuple):
    track: Any | None
    error: Exception | None = None  # por que a reserva não trouxe nada, para o aviso no canal


def names_of(track: Any) -> Track | None:
    """O artista e o título de uma faixa do player, só para comparar aqui dentro; ``None`` para ao vivo e o que não tem nome."""
    if track is None or track.is_stream or is_live(track):
        return None
    info = track.info
    return read_names(str(info.get("sourceName") or ""), str(info.get("author") or ""), str(info.get("title") or ""))


def song_of(track: Any) -> Track | None:
    """O mesmo, mas ``None`` também para o que não pode ser contado a um serviço de fora: arquivo, áudio direto e link secreto."""
    names = names_of(track)
    return names if names is not None and public_link(track.info.get("uri")) else None


def title_of(track: Any) -> Track:
    """O artista e o título ou, sem artista, só o título do que não tem artista (as recomendações do SoundCloud): serve para não repetir uma música."""
    return names_of(track) or Track("", str(track.info.get("title") or ""))


# ---------------------------------------------------------------------- pelo gosto da call


async def _similar(player: Any, sources: Iterable[Seed]) -> dict[SongKey, list[Similar]]:
    """A lista de cada ponto de partida. A que falhou, ou cuja vez não chegou, fica de fora: valem as outras."""
    songs = player.bot.pool.similar_songs

    async def read(song: Track) -> list[Similar]:
        try:
            return await songs.read(song, Turn.AUTOPLAY, TURN_WAIT_S)
        except LastFmUnavailable:
            return []

    asked = [seed.song for seed in sources]
    found = await asyncio.gather(*(read(song) for song in asked))
    return {song_key(song): rows for song, rows in zip(asked, found, strict=True)}


async def _by_taste(
    player: Any, now: Track | None, starts: list[Any], out: set[SongKey], rng: random.Random
) -> tuple[Any | None, list[Any]]:
    """A escolhida ou, sem ela, tudo o que o Last.fm trouxe (também o que as recusas puxam para baixo), só pelo nome, para o último recurso."""
    songs, taste = player.bot.pool.similar_songs, player.taste
    if not songs.configured:
        return None, []
    sources = seeds(now, taste, player.people_here())
    if not sources:  # tudo o que tocou foi recusado, ou não era de ninguém da call
        sources = [Seed(song, NOW_CHOSEN_WEIGHT) for song in map(song_of, starts) if song is not None][:1]
    lists = await _similar(player, sources)
    used = {
        song_key(seed.song) for seed in sources
    }  # a lista de um ponto de partida recusado não pesa contra ela mesma
    against = [songs.known(song) for song in disliked(taste) if song_key(song) not in used]
    found, skipped = ranked(sources, lists, against), set(out)
    for _ in range(TRIES):
        song = pick(found, player.taste, skipped, rng)
        if song is None:
            break
        try:
            match = await player.bot.pool.deezer_songs.find(song, Turn.AUTOPLAY, TURN_WAIT_S)
        except DeezerDown:
            return _by_name(player, song), []
        if match is not None:
            return deezer_track(player, match), []
        skipped.add(song_key(song))
    return None, [_by_name(player, scored.song) for scored in ranked(sources, lists)]


# ---------------------------------------------------------------------- faixas


def _partial(player: Any, **fields: Any) -> PartialTrack:
    return PartialTrack(requester=player.bot.user.id, autoplay=True, **fields)


def _by_name(player: Any, song: Track) -> PartialTrack:
    return _partial(player, title=song.title, author=song.artist, source_name=BY_NAME)


def deezer_track(player: Any, song: DeezerSong) -> PartialTrack:
    track = _partial(
        player,
        uri=song.link,
        author=song.artist,
        title=song.title,
        thumb=song.cover,
        duration=song.duration_ms,
        source_name="deezer",
        identifier=song.id,
    )
    if song.isrc:
        track.info["isrc"] = song.isrc
    track.info["extra"].update(
        artist_id=song.artist_id,
        authors=[fix_characters(song.artist)],
        authors_md=md_link(song.artist, f"https://www.deezer.com/artist/{song.artist_id}"),
    )
    return track


def _spotify_url(obj: object) -> str:
    """A URL do Spotify de um objeto da API, ou vazia."""
    urls = obj.get("external_urls") if isinstance(obj, dict) else None
    return (urls.get("spotify") or "") if isinstance(urls, dict) else ""


def spotify_tracks(player: Any, result: object) -> list[PartialTrack]:
    """As faixas da busca do Spotify; a que veio sem id ou link sai."""
    page = result.get("tracks") if isinstance(result, dict) else None
    items = page.get("items") if isinstance(page, dict) else None
    found = []
    for item in items if isinstance(items, list) else []:
        uri = _spotify_url(item)
        if not uri or not item.get("id"):
            continue
        artists = [artist for artist in item.get("artists") or [] if isinstance(artist, dict) and artist.get("name")]
        album = item.get("album") if isinstance(item.get("album"), dict) else {}
        images = album.get("images") or []
        track = _partial(
            player,
            uri=uri,
            author=artists[0]["name"] if artists else "Unknown Artist",
            title=item.get("name") or "",
            thumb=(images[0].get("url") or "") if images and isinstance(images[0], dict) else "",
            duration=item.get("duration_ms") or 0,
            source_name="spotify",
            identifier=item["id"],
        )
        track.info["extra"].update(
            authors=[fix_characters(artist["name"]) for artist in artists],
            authors_md=", ".join(md_link(artist["name"], _spotify_url(artist)) for artist in artists),
        )
        found.append(track)
    return found


# ---------------------------------------------------------------------- reserva


async def _node_tracks(player: Any, query: str) -> list[Any]:
    found = await player.node.get_tracks(
        query,
        track_cls=LavalinkTrack,
        playlist_cls=LavalinkPlaylist,
        autoplay=True,
        requester=player.bot.user.id,
    )
    return list(getattr(found, "tracks", found) or [])


async def _soundcloud_related(player: Any, start: Any) -> list[Any]:
    ytdl = getattr(player.bot.pool, "ytdl", None)
    if ytdl is None:
        return []
    link = f"{str(start.uri).split('?')[0]}/recommended"
    page = await player.bot.loop.run_in_executor(None, lambda: ytdl.extract_info(link, download=False))
    return [
        _partial(player, uri=row["url"], title=row["title"], source_name="soundcloud", identifier=row.get("id") or "")
        for row in (page or {}).get("entries") or []
        if row.get("url") and row.get("title")
    ]


async def _related(player: Any, start: Any) -> list[Any]:
    """O que a própria fonte da música de agora recomenda."""
    source, extra = start.info["sourceName"], start.info.get("extra") or {}
    if source == "youtube" and player.native_yt and start.ytid:
        return await _node_tracks(player, f"https://www.youtube.com/watch?v={start.ytid}&list=RD{start.ytid}")
    if source == "soundcloud":
        return await _soundcloud_related(player, start)
    if source != "deezer":
        return []
    if "deezer" in player.node.info["sourceManagers"] and not player.bot.pool.config["FORCE_USE_DEEZER_CLIENT"]:
        return await _node_tracks(player, f"dzrec:{start.identifier}")
    if not (artist_id := extra.get("artist_id")):
        return []
    rows = await player.bot.deezer.get_artist_radio_info(artist_id)
    return [deezer_track(player, song) for row in rows or [] if (song := read_song(row))]


async def _spotify_search(player: Any, artist: str) -> list[Any]:
    return spotify_tracks(player, await player.bot.spotify.track_search(artist, limit=SPOTIFY_RESULTS))


def _reserve_steps(player: Any, start: Any) -> Iterable[Any]:
    """As buscas da reserva, na ordem. A última é a do nome do artista."""
    yield _related(player, start)
    source, names = start.info["sourceName"], names_of(start)
    artist = names.artist if names else str(start.info.get("author") or "").split(",")[0]
    if not artist:
        return
    if source == "spotify" and "spotify" not in player.node.info["sourceManagers"] and player.bot.spotify:
        yield _spotify_search(player, artist)
    own = providers_dict.get(source)
    providers = [own, *(name for name in player.node.search_providers if name != own)] if own else None
    for provider in providers or player.node.search_providers:
        if not provider.startswith("jssearch"):
            yield _node_tracks(player, f"{provider}:{artist}")


def _first_open(starts: Iterable[Any], found: Iterable[Any], taste: Taste, out: set[SongKey]) -> Any | None:
    """A primeira da lista que passa pelas janelas, pelas recusas e que não é outra gravação (a não ser que a de partida também seja)."""
    allowed = {mark for start in starts for mark in recording_marks(title_of(start))}
    tracks: dict[SongKey, tuple[Track, Any]] = {}
    for track in found:
        song = title_of(track)
        if not track.is_stream and song.title and not recording_marks(song) - allowed:
            tracks.setdefault(song_key(song), (song, track))
    left = open_songs([song for song, _ in tracks.values()], taste, out)
    return tracks[song_key(left[0])][1] if left else None


async def _reserve(player: Any, starts: list[Any], heard: list[Any], out: set[SongKey]) -> Choice:
    """A primeira que serve nas buscas a partir de cada música de ``starts``. Se nenhuma serve, o último recurso: ``heard`` (o que o Last.fm trouxe) e
    tudo o que as buscas trouxeram, primeiro com os artistas recusados ainda fora e depois com eles."""
    error: Exception | None = None
    heard = list(heard)
    for start in starts:
        hung = False
        for step in _reserve_steps(player, start):
            try:
                async with asyncio.timeout(SOURCE_S):
                    found = await step
            except wavelink.TrackNotFound:
                continue
            except Exception as problem:  # noqa: BLE001 - uma fonte fora não impede a próxima; só o tipo vai ao log
                logger.warning("Autoplay: uma busca da reserva falhou (%s)", type(problem).__name__)
                error, hung = problem, hung or isinstance(problem, TimeoutError)
                continue
            if (track := _first_open([start], found, player.taste, out)) is not None:
                return Choice(track)
            heard.extend(found)
        if hung:
            break  # repetir a espera com outra música só aumentaria o silêncio
    for taste in (player.taste, forgive_artists(player.taste)):
        if (track := _first_open(starts, heard, taste, out)) is not None:
            return Choice(track)
    return Choice(None, error)


# ---------------------------------------------------------------------- escolha


def _starts(player: Any, now: Any) -> list[Any]:
    """De onde a busca parte: a música de agora e as que já tocaram, da mais nova para a mais velha, uma por artista. As recusadas ficam por último:
    só contam quando não há outra, e seguem sem poder tocar (``open_songs``)."""
    songs = [track for track in (now, *reversed(player.played)) if track is not None and not is_live(track)]
    keys = [song_key(title_of(track)) for track in songs]
    found: dict[object, Any] = {}
    for key, track in sorted(zip(keys, songs, strict=True), key=lambda pair: pair[0] in player.taste.gone):
        found.setdefault(key[0] or key, track)
    return list(found.values())[:STARTS]


async def choose_song(player: Any, now: Any, rng: random.Random) -> Choice:
    """A próxima música da call a partir de ``now`` (a que toca, ou a que acabou)."""
    out = {song_key(title_of(track)) for track in (now, *player.queue) if track is not None}
    starts, heard = _starts(player, now), []
    try:
        track, heard = await _by_taste(player, song_of(now), starts, out, rng)
    except Exception as error:  # noqa: BLE001 - o autoplay segue pela reserva; só o tipo vai ao log
        logger.warning("Autoplay: a escolha pelo gosto da call falhou (%s)", type(error).__name__)
        track = None
    choice = Choice(track) if track is not None else await _reserve(player, starts, heard, out)
    return choice if choice.track is None else Choice(_from_autoplay(player, choice.track, now))


def _from_autoplay(player: Any, track: Any, now: Any) -> Any:
    """A faixa marcada como do autoplay, com a música de que partiu para as telas ("Recomendação")."""
    extra = track.info.setdefault("extra", {})
    extra.update(autoplay=True, requester=player.bot.user.id)
    if now is not None:
        extra["related"] = {"title": now.title, "uri": now.uri}
    track.playlist = None
    return track
