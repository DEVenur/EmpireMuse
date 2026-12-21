"""O que `/queue clear` e `/queue move` escolhem na fila: as músicas que passam por todos os filtros pedidos. Só escolhe; quem tira ou
move é o ``PlayerControlService``, que confere quem pode."""

from __future__ import annotations

from typing import Any, Iterable

from empiremuse.player.call import bot_channel
from empiremuse.utils.music.converters import md_link
from empiremuse.utils.others import CustomContext


def select_tracks(req: Any, song_list: Iterable[Any]) -> list[Any]:
    """As músicas de ``song_list`` escolhidas pelos filtros de ``req``, na ordem. Preenche os filtros usados e os links de playlist."""
    filters, final_filters, playlist_hyperlink = req.filters, req.final_filters, req.playlist_hyperlink
    min_duration, max_duration = req.min_duration, req.max_duration
    song_name, song_author, playlist, user, inter = req.song_name, req.song_author, req.playlist, req.user, req.inter
    amount = amount_counter = max(0, req.amount or 0)
    in_call = getattr(bot_channel(req.player.bot, inter.guild_id), "voice_states", {})
    duplicated_titles: set[str] = set()
    tracklist: list[Any] = []

    for t in song_list:
        if amount and amount_counter < 1:
            break

        temp_filter = list(filters)

        if "duplicates" in temp_filter:
            if (title := f"{t.author} - {t.title}".lower()) in duplicated_titles:
                temp_filter.remove("duplicates")
                final_filters.add("duplicates")
            else:
                duplicated_titles.add(title)

        if "time_below" in temp_filter and t.duration >= min_duration:
            temp_filter.remove("time_below")
            final_filters.add("time_below")

        elif "time_above" in temp_filter and t.duration <= max_duration:
            temp_filter.remove("time_above")
            final_filters.add("time_above")

        if "song_name" in temp_filter:
            title = t.title.replace("️", "").lower().split()

            query_words = song_name.lower().split()

            word_count = 0

            for query_word in song_name.lower().split():
                for title_word in title:
                    if query_word in title_word:
                        title.remove(title_word)
                        word_count += 1
                        break

            if word_count == len(query_words):
                temp_filter.remove("song_name")
                final_filters.add("song_name")

        if "song_author" in temp_filter and song_author.lower() in t.author.replace("️", "").lower():
            temp_filter.remove("song_author")
            final_filters.add("song_author")

        if "user" in temp_filter and user.id == t.requester:
            temp_filter.remove("user")
            final_filters.add("user")

        elif "absent_members" in temp_filter and t.requester not in in_call:
            temp_filter.remove("absent_members")
            final_filters.add("absent_members")

        playlist_link = None

        if "playlist" in temp_filter:
            if playlist == t.playlist_name.replace("️", "") or (
                isinstance(inter, CustomContext) and playlist.lower() in t.playlist_name.replace("️", "").lower()
            ):
                playlist_link = md_link(t.playlist_name, t.playlist_url)
                temp_filter.remove("playlist")
                final_filters.add("playlist")

        if not temp_filter:
            tracklist.append(t)
            if playlist_link:
                playlist_hyperlink.add(playlist_link)

            if amount:
                amount_counter -= 1

    return tracklist
