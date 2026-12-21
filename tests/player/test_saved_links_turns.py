"""A conferência dos links guardados: threads de DNS próprias, a vez de cada pessoa e os prazos. O filtro e a busca são os de verdade; o
relógio, o DNS e as threads são simulados."""

import asyncio
from types import SimpleNamespace

import pytest

from empiremuse.player.refs import RefStore
from empiremuse.player.results import Refused
from empiremuse.player.search import LINKS_TURN_WAIT_S, LINKS_WAIT_S, PlayerSearch
from empiremuse.utils import url_guard
from tests.support.simulated_loop import DnsThreads, simulated_run

pytestmark = [pytest.mark.critical, pytest.mark.regression]

ONE, TWO, THREE = 1, 2, 3
TYPED = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
BUSY = Refused("busy", {"reason": "timeout"})


class Dns:
    """O DNS do sistema: ``seconds`` por site; os de ``hang`` levam ``hang_s``."""

    def __init__(self, monkeypatch, seconds, hang=(), hang_s=40.0):
        self.seconds, self.hang, self.hang_s = seconds, hang, hang_s
        self.asked, self._last = [], 0.0
        self.saved = DnsThreads(2, lambda: self._last)
        monkeypatch.setattr(url_guard.socket, "getaddrinfo", self._answer)
        monkeypatch.setattr(url_guard, "_RESOLVER_POOL", DnsThreads(4, lambda: self._last))
        monkeypatch.setattr(url_guard, "_SAVED_LINK_POOL", self.saved, raising=False)
        self.search = PlayerSearch(SimpleNamespace(), RefStore(lambda: 0.0))

    def _answer(self, host, port, **_):
        self.asked.append(host)
        self._last = self.hang_s if host.startswith(tuple(self.hang)) else self.seconds
        return [(2, 1, 6, "", ("93.184.215.14", 0))]

    async def play(self, person, sites, at=0.0, name=None):
        """A conferência de uma playlist com ``sites`` sites, pedida aos ``at`` segundos: quantos ficaram de fora e quanto levou."""
        await asyncio.sleep(at)
        started = now()
        links = [f"https://{name or f'p{person}'}-{n}.bandcamp.com/track/a" for n in range(sites)]
        unsafe = await self.search.unsafe_links(person, links)
        return (unsafe if isinstance(unsafe, Refused) else len(unsafe)), now() - started


def now():
    return asyncio.get_running_loop().time()


@pytest.mark.parametrize("at, sites", [(0.05, 1), (1.0, 1), (1.0, 20)])
def test_each_person_has_a_turn_beside_a_large_playlist(monkeypatch, at, sites):
    async def scene():
        dns = Dns(monkeypatch, 0.12)
        _, (left_out, took) = await asyncio.gather(dns.play(ONE, 200), dns.play(TWO, sites, at))
        return left_out, took

    left_out, took = simulated_run(scene())

    assert left_out == 0
    assert took == pytest.approx(sites * 0.12, abs=0.13)


def test_several_requests_of_one_person_share_one_turn(monkeypatch):
    async def scene():
        dns = Dns(monkeypatch, 0.12)
        again = [dns.play(ONE, 200, at, name=f"again{at}") for at in range(0, 19, 3)]
        *_, (left_out, _) = await asyncio.gather(*again, dns.play(TWO, 20, 9.5))
        return left_out

    assert simulated_run(scene()) == 0


@pytest.mark.parametrize("requests", [1, 7])
def test_two_large_playlists_take_turns_with_a_third_person(monkeypatch, requests):
    async def scene():
        dns = Dns(monkeypatch, 0.12)
        large = [dns.play(person, 200, name=f"p{person}r{n}") for n in range(requests) for person in (ONE, TWO)]
        *_, (left_out, took) = await asyncio.gather(*large, dns.play(THREE, 20, 1.0))
        return left_out, took

    left_out, took = simulated_run(scene())

    assert left_out == 0
    assert took < LINKS_WAIT_S / 2


def test_a_dns_that_does_not_answer_holds_neither_another_person_nor_a_typed_link(monkeypatch):
    async def typed(at):
        await asyncio.sleep(at)
        started = now()
        await url_guard.ensure_public_url(TYPED)  # é o que o ``/play`` e o ``/player/queue`` chamam
        return now() - started

    async def scene():
        dns = Dns(monkeypatch, 0.12, hang=["p1"])
        plays = [dns.play(ONE, 200, at) for at in (0, 3, 6)]
        links = asyncio.gather(*(typed(at) for at in (1, 6, 9, 11)))
        *hung, (left_out, _) = await asyncio.gather(*plays, dns.play(TWO, 20, 1.0))
        return hung, left_out, max(await links), dns.saved.free

    hung, left_out, slowest, free = simulated_run(scene())

    assert left_out == 0
    assert slowest == pytest.approx(0.12)
    assert [answer for answer, _ in hung] == [BUSY] * 3  # nenhum link foi olhado até o fim: não são links ruins
    assert free == 1  # a thread segue presa, e a vaga com ela


def test_the_place_opens_only_when_the_thread_does_and_the_wait_ends_as_busy(monkeypatch):
    async def scene():
        dns = Dns(monkeypatch, 0.12, hang=["p1", "p2"], hang_s=12.0)
        first = asyncio.gather(dns.play(ONE, 1), dns.play(TWO, 1))
        early, late = await asyncio.gather(dns.play(THREE, 20, 1.0), dns.play(THREE + 1, 20, 7.0))
        return await first, early, late, dns.asked

    first, (early, waited), (late, took), asked = simulated_run(scene())

    assert [answer for answer, _ in first] == [BUSY] * 2
    assert (early, waited) == (BUSY, pytest.approx(LINKS_TURN_WAIT_S))
    assert (late, took) == (0, pytest.approx(5.0 + 20 * 0.12))  # os 8 s só correm a partir da primeira vaga
    assert not [host for host in asked if host.startswith("p3-")]


def test_one_site_with_a_slow_dns_is_busy_and_not_a_bad_link(monkeypatch):
    async def scene():
        return await Dns(monkeypatch, 5.5).play(ONE, 1)

    assert simulated_run(scene())[0] == BUSY


@pytest.mark.parametrize("held_s", [5.9, 9.9])
def test_the_wait_for_the_turn_and_the_check_end_in_fourteen_seconds(monkeypatch, held_s):
    async def scene():
        dns = Dns(monkeypatch, 0.5, hang=["p1", "p2"], hang_s=held_s)
        *_, (_, took) = await asyncio.gather(dns.play(ONE, 1), dns.play(TWO, 1), dns.play(THREE, 200))
        return took

    assert simulated_run(scene()) <= 14.0  # o painel desiste em 20 s, e a música ainda precisa entrar na fila


def test_what_was_not_checked_in_time_stays_out_and_the_site_with_more_songs_goes_first(monkeypatch):
    async def scene():
        dns = Dns(monkeypatch, 3.0)
        songs = [f"https://www.youtube.com/watch?v=dQw4w9WgXc{n}" for n in range(2)]
        links = [f"https://artist{n}.bandcamp.com/track/a" for n in range(3)]
        return await dns.search.unsafe_links(ONE, [*links, *songs]) == set(links[1:]), dns.asked

    checked, asked = simulated_run(scene())

    assert checked
    assert asked == ["www.youtube.com", "artist0.bandcamp.com", "artist1.bandcamp.com"]


def test_a_cancelled_request_leaves_the_line_at_once(monkeypatch):
    async def scene():
        dns = Dns(monkeypatch, 0.12)
        large = [asyncio.create_task(dns.play(person, 200)) for person in (ONE, TWO)]
        waiting = asyncio.create_task(dns.play(THREE, 20, 0.05))
        await asyncio.sleep(0.1)
        for task in (*large, waiting):
            task.cancel()
        await asyncio.gather(*large, waiting, return_exceptions=True)
        started = len(dns.asked)
        left_out, took = await dns.play(THREE + 1, 20)
        return started, len(dns.asked) - started, left_out, took, dns.saved.free

    started, after, left_out, took, free = simulated_run(scene())

    assert (started, after, left_out, free) == (
        2,
        20,
        0,
        2,
    )  # as duas que já estavam no DNS terminam; nenhuma outra começa
    assert took == pytest.approx(20 * 0.12, abs=0.13)
