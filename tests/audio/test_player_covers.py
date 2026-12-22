"""As capas do player: WebP feito no processo isolado, uma busca por capa, cache por bytes e a vez cedida à Jukebox (PT-24)."""

import asyncio
import io

import pytest
from PIL import Image

from empiremuse.rules.cover import COVER_RAW_BYTES, parse_cover_hosts
from empiremuse.utils.music import covers, player_covers
from empiremuse.utils.music.cover_fetch import CoverError
from empiremuse.utils.music.covers import CoverService
from empiremuse.utils.music.player_covers import (
    FLIGHTS_MAX,
    SHARE,
    Cover,
    PlayerCovers,
    Turns,
    convert_in_worker,
    split_images,
)

pytestmark = pytest.mark.critical

HOSTS = parse_cover_hosts("i.ytimg.com")
JPEG = b"\xff\xd8\xff\xe0" + bytes(20)


def url(n):
    return f"https://i.ytimg.com/vi/{n}/hqdefault.jpg"


def webp(size=20):
    body = b"WEBP" + bytes(size)
    return b"RIFF" + len(body).to_bytes(4, "little") + body


async def settle():
    for _ in range(30):
        await asyncio.sleep(0)


class Site:
    """O site das capas e a conversão; com ``gate``, os pedidos esperam por ele."""

    def __init__(self, gate=None):
        self.gate, self.asked, self.flying, self.most, self.converting, self.most_converting = gate, [], 0, 0, 0, 0

    async def fetch(self, address):
        self.asked.append(str(address))
        self.flying += 1
        self.most = max(self.most, self.flying)
        try:
            if self.gate is not None:
                await self.gate.wait()
            await asyncio.sleep(0)
            return JPEG
        finally:
            self.flying -= 1

    async def convert(self, fmt, data):
        assert (fmt, data) == ("JPEG", JPEG)
        self.converting += 1
        self.most_converting = max(self.most_converting, self.converting)
        await asyncio.sleep(0)
        self.converting -= 1
        return webp(10), webp(20)

    def covers(self, **kw):
        kw = {"fetch": self.fetch, "convert": self.convert, "ready": lambda: True, "clock": lambda: 0.0, **kw}
        return PlayerCovers(HOSTS, **kw)


def picture(fmt, size, color=(200, 30, 30)):
    body = io.BytesIO()
    Image.new("RGB", size, color).save(body, fmt)
    return body.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fmt", "size", "sides"),
    [("JPEG", (1280, 720), [96, 480]), ("PNG", (300, 200), [96, 200]), ("WEBP", (50, 50), [50, 50])],
)
async def test_the_isolated_process_returns_both_sizes_without_enlarging(fmt, size, sides):
    images = await convert_in_worker(fmt, picture(fmt, size))

    opened = [Image.open(io.BytesIO(image)) for image in images]
    assert [(image.format, image.size) for image in opened] == [("WEBP", (side, side)) for side in sides]
    assert all(
        abs(channel - wanted) < 12 for channel, wanted in zip(opened[1].convert("RGB").getpixel((5, 5)), (200, 30, 30))
    )


@pytest.mark.asyncio
async def test_a_broken_image_is_a_failure_and_not_an_image():
    with pytest.raises(CoverError):
        await convert_in_worker("JPEG", JPEG)


@pytest.mark.parametrize(
    "out", [b"", webp(), len(webp()).to_bytes(4, "big") + webp(), b"\0\0\0\x05abcde" * 2, b"\xff\xff\xff\xff" + webp()]
)
def test_only_two_whole_webp_images_leave_the_process(out):
    with pytest.raises(CoverError):
        split_images(out)


@pytest.mark.asyncio
async def test_one_fetch_serves_everyone_and_both_sizes():
    site = Site()
    service = site.covers()
    found = await asyncio.gather(*(service.webp(url(1), side, 1) for side in (96, 480) * 5))

    assert found == [Cover(webp(10)), Cover(webp(20))] * 5
    assert await service.webp(url(1), 96, 1) == Cover(webp(10))
    assert site.asked == [url(1)]


@pytest.mark.asyncio
async def test_with_240_new_covers_the_jukebox_still_draws_first():
    gate, drawing = asyncio.Event(), asyncio.Event()
    site, jukebox_site = Site(gate), Site(drawing)

    async def pixels(fmt, data):
        return bytes(COVER_RAW_BYTES)

    jukebox = CoverService(HOSTS, fetch=jukebox_site.fetch, decode=pixels, clock=lambda: 0.0)
    service = site.covers(quiet=jukebox.quiet)
    tasks = [asyncio.create_task(service.webp(url(n), 96, n // SHARE)) for n in range(240)]
    await settle()
    asked, waiting = len(site.asked), sum(task.done() for task in tasks)

    disc = asyncio.create_task(jukebox.pixels(url("disco")))
    await settle()
    gate.set()
    await settle()
    while_drawing = len(site.asked)
    drawing.set()
    drawn = await disc
    found = await asyncio.gather(*tasks)

    assert (asked, waiting) == (2, 240 - FLIGHTS_MAX)  # duas buscas; o que não cabe na fila volta logo como pendente
    assert while_drawing == 2  # com a Jukebox em voo, nenhuma busca nova do player
    assert (len(drawn.pixels), drawn.pending) == (COVER_RAW_BYTES, False)
    assert (site.most, site.most_converting) == (2, 1)
    assert [cover.pending for cover in found] == [False] * FLIGHTS_MAX + [True] * (240 - FLIGHTS_MAX)


@pytest.mark.regression
@pytest.mark.asyncio
async def test_one_person_does_not_hold_the_covers_of_the_others():
    gate = asyncio.Event()
    site = Site(gate)
    service = site.covers()
    many = [asyncio.create_task(service.webp(url(n), 96, 1)) for n in range(240)]
    await settle()
    refused = [task.result() for task in many if task.done()]
    other = asyncio.create_task(service.webp(url("outra"), 96, 2))
    await settle()
    gate.set()
    await asyncio.gather(*many, other)

    assert refused == [Cover(pending=True)] * (240 - SHARE)
    assert other.result() == Cover(webp(10))
    assert site.asked.index(url("outra")) <= 3  # as duas que já corriam e, no rodízio, no máximo mais uma


@pytest.mark.asyncio
async def test_a_cover_that_leaves_the_line_gives_the_turn_to_the_next():
    turns, order = Turns(1), []
    gate = asyncio.Event()

    async def use(who):
        async with turns.hold(who):
            order.append(who)
            await gate.wait()

    tasks = [asyncio.create_task(use(who)) for who in (1, 1, 2, 3)]
    await settle()
    tasks[1].cancel()  # na fila
    tasks[0].cancel()  # com a vez
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    async with turns.hold(4):
        order.append(4)

    assert order == [1, 2, 3, 4]


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["fetch", "convert"])
async def test_each_step_waits_for_the_jukebox(step):
    quiet = {"fetch": asyncio.Event(), "convert": asyncio.Event()}
    order = iter(("fetch", "convert"))
    quiet["convert" if step == "fetch" else "fetch"].set()
    site = Site()

    async def jukebox():
        await quiet[next(order)].wait()

    task = asyncio.create_task(site.covers(quiet=jukebox).webp(url(1), 96, 1))
    await settle()
    done = len(site.asked), site.most_converting
    quiet[step].set()

    assert await task == Cover(webp(10))
    assert done == ((0, 0) if step == "fetch" else (1, 0))


@pytest.mark.asyncio
async def test_the_cache_is_bounded_by_bytes(monkeypatch):
    monkeypatch.setattr(player_covers, "CACHE_BYTES", 200)
    site = Site()
    service = site.covers()
    for n in range(10):
        await service.webp(url(n), 96, 1)

    assert 0 < service.cached_bytes <= 200


@pytest.mark.asyncio
async def test_a_cover_that_is_late_is_pending_and_arrives_later():
    gate = asyncio.Event()
    site = Site(gate)
    service = site.covers(wait_s=0)
    first = await service.webp(url(1), 480, 1)
    gate.set()
    await settle()

    assert first == Cover(pending=True)
    assert await service.webp(url(1), 480, 1) == Cover(webp(20))
    assert len(site.asked) == 1


@pytest.mark.asyncio
async def test_other_hosts_and_failures_have_no_cover_and_the_log_has_no_address(caplog):
    site = Site()

    async def page(address):
        site.asked.append(str(address))
        return b"<html>" + bytes(20)

    service = site.covers(fetch=page)
    outside = ["https://example.com/a.jpg", "http://i.ytimg.com/a.jpg", "https://xi.ytimg.com/a.jpg", None, 7]
    assert [await service.webp(raw, 96, 1) for raw in outside] == [Cover()] * 5
    assert site.asked == []
    assert [await service.webp(url("segredo"), 96, 1) for _ in range(2)] == [Cover()] * 2
    assert len(site.asked) == 1  # a falha é lembrada
    assert "segredo" not in caplog.text and "(format)" in caplog.text


@pytest.mark.asyncio
async def test_without_the_sandbox_nothing_is_fetched():
    site = Site()

    assert await site.covers(ready=lambda: False).webp(url(1), 96, 1) == Cover()
    assert site.asked == []


@pytest.mark.asyncio
async def test_closing_stops_what_is_in_flight():
    site = Site(asyncio.Event())
    service = site.covers()
    task = asyncio.create_task(service.webp(url(1), 96, 1))
    await settle()
    await service.aclose()

    assert await task == Cover()
    assert site.flying == 0


@pytest.mark.asyncio
async def test_the_player_waits_for_the_jukebox_of_the_process(monkeypatch):
    calls = []

    class Jukebox:
        async def quiet(self):
            calls.append("quiet")

    monkeypatch.setattr(covers, "_SERVICE", None)
    await covers.jukebox_quiet()
    monkeypatch.setattr(covers, "_SERVICE", Jukebox())
    await covers.jukebox_quiet()

    assert calls == ["quiet"]


@pytest.mark.asyncio
async def test_bad_links_and_missing_tracks_log_one_fixed_code_each_without_any_part_of_the_input(caplog):
    service = Site().covers()
    bad = ["segredoabc/x.jpg", "outracoisa:x", "javascripx:alert", "ftp://i.ytimg.com/a.jpg", None, 7, ""]
    assert [await service.webp(raw, 96, 1) for raw in bad] == [Cover()] * len(bad)
    for kind in ("t", "t", "zz"):
        service.not_found(kind)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings.count("Capa do player não servida (url inválida)") == 1
    assert sorted(w for w in warnings if "sem link" in w) == [
        "Capa do player não servida (sem link de capa ?)",
        "Capa do player não servida (sem link de capa t)",
    ]
    assert not any(part in caplog.text for part in ("segredo", "outraco", "javascr", "ftp"))


@pytest.mark.regression
@pytest.mark.asyncio
async def test_rejected_cover_hosts_are_counted_without_logging_their_names(caplog):
    service = Site().covers()
    for label in ("first", "second", "third"):
        assert await service.webp(f"https://{label}.example/a.jpg", 96, 1) == Cover()

    assert [record.getMessage() for record in caplog.records] == [
        "Capa do player: host recusado (total=1)",
        "Capa do player: host recusado (total=2)",
    ]
