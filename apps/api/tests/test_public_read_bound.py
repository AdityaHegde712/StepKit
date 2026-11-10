"""The bound on the public read surface (M4 sweep finding 1, `docs/BUGLOG.md` B-019).

**The test that matters here is not "a seventeenth request gets 503".** That asserts a
semaphore exists, which is this repository's recurring defect dressed as a security test
(HANDOFF.md section 5). The one that matters is
`test_a_flood_of_anonymous_reads_cannot_queue_a_legitimate_reader`: it floods the page
route from the harness and measures what a *reader* experiences while the flood is in
flight. Delete `dependencies=[Depends(public_read_slot)]` from the three routers and it
goes red, because the reader's request then queues behind every flooder's turn at a
fifteen-connection pool instead of behind at most sixteen.

**And the bound must never refuse the demo**, which is the other half of the contract:
one phone opening one guide is a page plus eight images, and
`test_a_scan_loading_a_page_and_every_image_on_it_is_never_refused` is what keeps the
slot count honest about that. A bound that refuses the thing it exists to protect is
worse than no bound.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from stepkit_api import deps as deps_module
from stepkit_api.deps import (
    MAX_CONCURRENT_PUBLIC_READS,
    PUBLIC_READ_SLOT_WAIT_SECONDS,
)
from stepkit_core.domain import Guide

pytestmark = pytest.mark.integration

GuideFactory = Callable[..., Awaitable[Guide]]

#: How many anonymous readers hammer the page route at once.
#:
#: **This number was chosen by measurement, not by taste.** The separation it has to buy
#: is between a reader waiting behind sixteen admitted requests and a reader waiting
#: behind every flooder at once, and the second one only grows with the flood. Measured
#: on this harness against a twenty-step guide, with the router dependency deleted and
#: then restored:
#:
#:     flood   no bound   bounded
#:       150     0.57 s    --
#:       400     1.70 s    --
#:      1000     3.98 s    1.13 s
#:
#: At 150 the planted revert stayed **green**, which is the whole reason this constant is
#: 1000 and the whole reason the number was measured rather than assumed.
FLOOD = 1000

#: What a reader is allowed to wait while that flood is in flight.
#:
#: The bounded case is pinned near `PUBLIC_READ_SLOT_WAIT_SECONDS` by construction: the
#: reader gets a slot or is refused after one second, whatever the flood is doing. The
#: unbounded case is the flood's own cost and grows with it -- so a slower machine moves
#: 3.98 s up and leaves 1.13 s where it is. 2.5 s sits between them with roughly a
#: twofold margin on each side, and widens on exactly the hardware where a fixed
#: threshold would otherwise get flaky.
READER_DEADLINE_SECONDS = 2.5

#: One Windows timer tick. See the tolerance in the 503 probe below.
_CLOCK_TOLERANCE_SECONDS = 0.02

_IMAGE_SOURCE = re.compile(r'src="(/blobs/[0-9a-f]+)"')


async def test_a_flood_of_anonymous_reads_cannot_queue_a_legitimate_reader(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """The availability property, measured on a reader rather than on the semaphore.

    **Red if `public_read_slot` is removed from the routers.** Without it every one of
    the `FLOOD` requests is admitted at once, each takes a session out of a pool of
    fifteen, and a reader arriving mid-flood waits behind all of them. With it, at most
    `MAX_CONCURRENT_PUBLIC_READS` are in flight and the reader is either served or told
    to come back within `PUBLIC_READ_SLOT_WAIT_SECONDS` -- the point of a bound being
    that excess load is refused quickly, not served slowly.

    503 is a pass. An answer a client can act on, inside a deadline, is availability;
    being queued indefinitely is not.
    """
    guide = await make_drafted_guide(pages=20)
    path = f"/g/{guide.public_slug}"
    flood = [asyncio.create_task(client.get(path)) for _ in range(FLOOD)]
    try:
        # One turn of the loop, so every flooder has actually issued its request before
        # the reader's clock starts. Without this the test measures an empty service.
        await asyncio.sleep(0.05)
        started = time.perf_counter()
        reader = await client.get(path)
        elapsed = time.perf_counter() - started
    finally:
        for task in flood:
            task.cancel()
        await asyncio.gather(*flood, return_exceptions=True)

    # 503 is a pass: an answer a client can act on, inside a deadline, is what
    # availability means here. Being queued behind a thousand strangers is not.
    assert reader.status_code in (200, 503), reader.status_code
    assert elapsed < READER_DEADLINE_SECONDS, (
        f"a reader waited {elapsed:.2f}s behind a flood of {FLOOD}; the public read "
        "bound is not admitting work in bounded batches"
    )


async def test_a_scan_loading_a_page_and_every_image_on_it_is_never_refused(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """The demo, as concurrency: one page plus every picture on it, fetched at once.

    Red if `MAX_CONCURRENT_PUBLIC_READS` is ever set low enough to refuse a single
    phone, which is the failure mode that would make this bound worse than none.
    """
    guide = await make_drafted_guide(pages=8)

    page = await client.get(f"/g/{guide.public_slug}")
    urls = _IMAGE_SOURCE.findall(page.text)
    images = await asyncio.gather(*(client.get(url) for url in urls))

    assert page.status_code == 200
    assert len(urls) == 8, urls
    assert [image.status_code for image in images] == [200] * 8
    assert all(image.content for image in images)


async def test_a_blob_arrives_streamed_rather_than_built_in_memory(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """B-019's other half: the bytes are handed to the socket from the file.

    `FileResponse` is what makes an anonymous read cost a file descriptor instead of the
    whole blob resident twice. The observable difference on the wire is `accept-ranges`,
    which only a file-backed response sets -- so this is red if the handler goes back to
    `Response(content=await blobs.get(ref))`.

    Every header the route promised before is still asserted, because "it streams now"
    must not quietly mean "it serves something else".
    """
    guide = await make_drafted_guide(pages=1)
    page = await client.get(f"/g/{guide.public_slug}")
    url = _IMAGE_SOURCE.findall(page.text)[0]

    blob = await client.get(url)

    assert blob.status_code == 200
    assert blob.headers["accept-ranges"] == "bytes"
    assert blob.headers["etag"] == '"' + url.rsplit("/", 1)[1] + '"'
    assert blob.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert blob.headers["x-content-type-options"] == "nosniff"
    # Starlette's own mtime-derived validator must not reach the wire beside ours.
    assert "last-modified" not in blob.headers
    assert int(blob.headers["content-length"]) == len(blob.content)


@pytest.mark.parametrize("path", ["/g/{slug}", "/blobs/{key}", "/player/{slug}"])
async def test_a_read_with_no_slot_free_is_a_503_that_says_when_to_come_back(
    client: AsyncClient,
    make_drafted_guide: GuideFactory,
    caplog: pytest.LogCaptureFixture,
    app: FastAPI,
    path: str,
) -> None:
    """The refusal shape, on every anonymous read route (D-026.6, D-033).

    `/player/{slug}` joined this list after the bound shipped without it. It is the same
    kind of thing as `/g/{slug}` -- an unauthenticated read whose response is orders of
    magnitude larger than its request -- and it does *more* database work per hit, so
    leaving it out left the measured hole in B-019 half open. The parametrisation is the
    guard against that recurring: a new public read route that forgets the dependency is
    only caught here if somebody remembers to add it, which is why D-033 records mounting
    the bound on the router rather than the route.

    Arranged by taking every slot, exactly as the upload suite arranges its own 503, so
    the refusal is observed through the real dependency rather than through a patch of
    it. Red if a read route is mounted without the dependency, and red if the refusal
    stops carrying `Retry-After` or stops being counted by a fixed token.
    """
    guide = await make_drafted_guide(pages=1)
    page = await client.get(f"/g/{guide.public_slug}")
    key = _IMAGE_SOURCE.findall(page.text)[0].rsplit("/", 1)[1]
    target = path.format(slug=guide.public_slug, key=key)

    slots: asyncio.Semaphore = app.state.resources.public_read_slots
    for _ in range(MAX_CONCURRENT_PUBLIC_READS):
        await slots.acquire()
    try:
        with caplog.at_level(logging.WARNING, logger=deps_module.__name__):
            started = time.perf_counter()
            response = await client.get(target)
            elapsed = time.perf_counter() - started
    finally:
        for _ in range(MAX_CONCURRENT_PUBLIC_READS):
            slots.release()

    assert response.status_code == 503, response.text
    assert response.headers["retry-after"] == "1"
    # Tolerance, not slack. `asyncio.wait_for`'s deadline and `perf_counter` are two
    # different clocks, and on Windows the timer granularity is ~15.6 ms -- a refusal
    # measured at 0.9929 s against a 1.0 s wait is the scheduler rounding, not the bound
    # firing early. Asserting bare `>=` makes this test report on the host's clock
    # roughly one run in a few hundred, which is a test that fails for a reason nobody
    # can fix. The property is "the caller waited out the slot wait rather than being
    # refused on the spot", and one tick of tolerance keeps exactly that: an
    # instant refusal is ~0 s, three orders of magnitude away from this bound.
    assert elapsed >= PUBLIC_READ_SLOT_WAIT_SECONDS - _CLOCK_TOLERANCE_SECONDS
    assert "no_public_read_slot" in [record.__dict__.get("reason") for record in caplog.records]


async def test_the_read_bound_and_the_upload_bound_stay_two_numbers(
    client: AsyncClient, app: FastAPI
) -> None:
    """D-025.2's rule, applied to the dimension the M4 sweep added.

    The write edge bounds resident bytes; the read edge bounds concurrent extraction.
    They are sized against different quantities -- 200 MiB of body versus a fifteen-
    connection pool -- so a later tidy-up that unified them would silently delete
    whichever one it kept. Red if one semaphore ever serves both.
    """
    resources = app.state.resources

    assert resources.upload_slots is not resources.public_read_slots
    assert MAX_CONCURRENT_PUBLIC_READS > 0
