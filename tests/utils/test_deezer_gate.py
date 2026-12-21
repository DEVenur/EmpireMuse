"""A porta única do Deezer: quem passa na frente, quanto as listas em segundo plano podem usar e o descanso depois de uma falha.
Relógio e espera são dublês: o tempo só anda quando todos esperam."""

import asyncio
import heapq
import logging
from types import SimpleNamespace

import aiohttp
import pytest

from empiremuse.utils.deezer_gate import AT_ONCE, REFRESH_WAIT_S, REST_S, DeezerBusy, DeezerDown, DeezerGate
from empiremuse.utils.turns import Turn

pytestmark = [pytest.mark.asyncio, pytest.mark.critical]

QUOTA = {"error": {"code": 4, "message": "Quota limit exceeded Djavan"}}


class World:
    """``answers``: a resposta (ou o erro) de cada caminho. ``held``: o Deezer só responde quando o evento abre."""

    def __init__(self, **answers):
        self.now, self.answers, self.asked, self.open, self.most = 1000.0, answers, [], 0, 0
        self.answer_s = 0.0  # quanto o Deezer demora para responder, no relógio dublê
        self.held = asyncio.Event()
        self.held.set()
        self._sleeping = []
        self.gate = DeezerGate(self._request, clock=lambda: self.now, sleep=self._sleep)

    async def _sleep(self, seconds):
        wake = self.now + max(seconds, 0.001)
        while self.now < wake:
            self._sleeping.append(wake)
            await asyncio.sleep(0)
            if self._sleeping:  # o primeiro a acordar nesta volta anda o relógio até quem espera menos
                self.now, self._sleeping = max(self.now, min(self._sleeping)), []

    async def _request(self, path, params):
        self.asked.append((path, self.now))
        self.open += 1
        self.most = max(self.most, self.open)
        await self.held.wait()
        await (self._sleep(self.answer_s) if self.answer_s else asyncio.sleep(0))
        self.open -= 1
        answer = self.answers.get(path, {"data": []})
        if isinstance(answer, Exception):
            raise answer
        return answer

    def ask(self, path="ok", turn=Turn.AUTOPLAY, wait_s=5):
        return self.gate.ask(path, {}, turn, REFRESH_WAIT_S if turn is Turn.REFRESH else wait_s)

    def paths(self):
        return [path for path, _ in self.asked]


async def spin():
    for _ in range(20):
        await asyncio.sleep(0)


async def test_the_lists_in_the_background_take_one_a_second_and_the_autoplay_does_not_wait_for_them():
    world = World()

    await asyncio.gather(*(world.ask(f"lista {n}", Turn.REFRESH) for n in range(10)), world.ask("agora"))

    lists = [at for path, at in world.asked if path != "agora"]
    assert all(later - at >= 1 for at, later in zip(lists, lists[1:])) and lists[-1] - lists[0] < 12
    assert dict(world.asked)["agora"] == 1000.0


@pytest.mark.regression
async def test_slow_lists_leave_a_place_and_four_ask_at_a_time():
    world = World()
    world.held.clear()
    slow = [asyncio.ensure_future(world.ask("lista", Turn.REFRESH)) for _ in range(4)]
    await spin()
    assert world.open == AT_ONCE - 1

    now = [asyncio.ensure_future(world.ask("agora")) for _ in range(3)]
    await spin()
    assert world.open == AT_ONCE and world.paths()[-1] == "agora"

    world.held.set()
    done = await asyncio.gather(*slow, *now, return_exceptions=True)
    assert world.most == AT_ONCE
    # PR 324 (CodeRabbit): a espera pela vaga conta no prazo; as duas que esperavam o Deezer preso desistem nele
    assert [type(answer) for answer in done] == [dict] * 5 + [DeezerBusy] * 2


class SlowWorld(World):
    """Um relógio dublê exato para esperas de tamanhos diferentes: quando todos esperam, ele anda até quem acorda primeiro."""

    def __init__(self, answer_s):
        super().__init__()
        self.answer_s, self._wakes = answer_s, []

    async def _sleep(self, seconds):
        wake = asyncio.get_running_loop().create_future()
        heapq.heappush(self._wakes, (self.now + max(seconds, 0.001), id(wake), wake))
        await wake

    async def tick(self, work):
        while not work.done():
            await spin()
            if self._wakes:
                self.now, _, wake = heapq.heappop(self._wakes)
                if not wake.done():  # a espera de quem já desistiu (a vaga chegou antes do prazo)
                    wake.set_result(None)


async def test_with_a_slow_deezer_the_autoplay_does_not_wait_behind_the_screen_searches():
    """A sonda da T-1158: 40 buscas de Parecidas com o Deezer a 3 s por resposta seguravam o autoplay 14 s; a vez dele é de 5 s no máximo."""
    world = SlowWorld(answer_s=3.0)
    start = world.now

    async def autoplay():
        await world.ask("agora")
        return world.now - start

    work = asyncio.gather(*(world.ask(f"parecida {n}", Turn.SIMILAR, 60) for n in range(40)), autoplay())
    await world.tick(work)

    assert (await work)[-1] <= 5.0


@pytest.mark.regression
async def test_the_lists_that_waited_for_a_place_still_leave_one_a_second():
    """PR 324 (CodeRabbit): a ficha das listas era tirada na entrada; as que esperavam a vaga saíam juntas quando ela abria."""
    world = SlowWorld(answer_s=3.0)
    screen = [world.ask(f"parecida {n}", Turn.SIMILAR, 60) for n in range(3)]
    work = asyncio.gather(*screen, *(world.ask(f"lista {n}", Turn.REFRESH) for n in range(3)))
    await world.tick(work)

    lists = [at for path, at in world.asked if path.startswith("lista")]
    assert lists[0] >= 1003.0 and all(later - at >= 1 for at, later in zip(lists, lists[1:], strict=False))


def refused(status):
    return aiohttp.ClientResponseError(SimpleNamespace(real_url="https://x/?q=Djavan"), (), status=status)


@pytest.mark.parametrize(
    "error", [QUOTA, aiohttp.ClientConnectionError("Djavan"), TimeoutError(), ValueError("Djavan"), refused(503), refused(429)]
)  # fmt: skip
async def test_a_failure_of_a_list_rests_the_searches_too_and_the_log_has_no_names(error, caplog):
    world = World(lista=error)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(DeezerDown):
            await world.ask("lista", Turn.REFRESH)
        with pytest.raises(DeezerBusy):
            await world.ask("busca")
    assert world.paths() == ["lista"] and world.now == 1000.0 and "Djavan" not in caplog.text

    world.now += REST_S
    assert await world.ask("busca") == {"data": []}


async def test_an_error_about_one_question_does_not_stop_the_others():
    world = World(x={"error": {"code": 800}}, y=refused(404))
    for path in "xy":
        with pytest.raises(DeezerDown):
            await world.ask(path)

    assert await world.ask() == {"data": []}


async def test_a_list_waits_for_the_end_of_the_rest_but_not_of_a_second_one():
    """Uma falha não esvazia uma estação; com o Deezer fora, uma estação de 25 listas não leva 25 descansos para desistir."""
    world = World(cai=TimeoutError())
    with pytest.raises(DeezerDown):
        await world.ask("cai", Turn.REFRESH)
    assert await world.ask("volta", Turn.REFRESH) == {"data": []} and world.now >= 1000 + REST_S

    for _ in range(25):
        with pytest.raises(DeezerDown):
            await world.ask("cai", Turn.REFRESH)
    assert world.paths().count("cai") == 3 and world.now < 1000 + 3 * REST_S


async def test_who_waited_for_a_place_sees_the_rest():
    world = World(x=aiohttp.ClientConnectionError())
    world.held.clear()
    waiting = [asyncio.ensure_future(world.ask("x")) for _ in range(5)]
    await spin()
    world.held.set()
    failed = await asyncio.gather(*waiting, return_exceptions=True)

    assert len(world.asked) == AT_ONCE and [type(each) for each in failed] == [DeezerDown] * 4 + [DeezerBusy]


@pytest.mark.regression
async def test_delayed_slots_cannot_accumulate_a_burst_of_global_tokens():
    world = SlowWorld(answer_s=0)
    held = asyncio.Event()
    request = world.gate._request

    async def blocked(path, params):
        if path == "held":
            await held.wait()
        return await request(path, params)

    world.gate._request = blocked
    active = [asyncio.create_task(world.ask("held")) for _ in range(AT_ONCE)]
    await spin()
    waiting = []
    for _ in range(12):
        world.now += 1
        waiting.append(asyncio.create_task(world.ask("queued", wait_s=60)))
        await spin()
    queued = asyncio.gather(*waiting)
    held.set()
    await asyncio.gather(*active)
    await world.tick(queued)
    await queued
    times = [at for path, at in world.asked if path == "queued"]
    assert all(times[i + 5] - at >= 0.19 for i, at in enumerate(times[:-5]))
