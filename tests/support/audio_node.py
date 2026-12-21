"""Um nó de áudio com a forma do ``wavelink.Node`` que a busca do player usa."""

import asyncio

from empiremuse.wavelink import TrackNotFound


class AudioNode:
    def __init__(self, *providers, sources=(), answers=None):
        self.identifier, self.is_available, self.available, self.players = "n", True, True, {}
        self.search_providers, self.info = list(providers), {"sourceManagers": list(sources)}
        self.answers, self.asked, self.flying, self.most = dict(answers or {}), [], 0, 0
        self.gate = None  # um ``asyncio.Event``: os pedidos esperam por ele

    async def get_tracks(self, query, *, track_cls, playlist_cls, requester, retry_on_failure):
        assert retry_on_failure is False
        self.asked.append(query)
        self.flying += 1
        self.most = max(self.most, self.flying)
        try:
            if self.gate is not None:
                await self.gate.wait()
            await asyncio.sleep(0)
            answer = self.answers.get(query, self.answers.get(query.split(":", 1)[0], TrackNotFound(query)))
            if isinstance(answer, BaseException):
                raise answer
            return answer
        finally:
            self.flying -= 1


class Listing:
    def __init__(self, name, tracks):
        self.name, self.tracks = name, tracks
