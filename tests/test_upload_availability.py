"""`POST /guides` must stay answerable while somebody is uploading slowly (M3 H1).

**Why this lives here and not beside the other upload tests.** `apps/api/tests` owns what
one upload *is*: its size bound, its content type, its rows. This module owns a property
of the endpoint as a whole -- that one client cannot make it unavailable to another --
which is not a fact about any single request and is not asserted anywhere that only ever
sends one.

The defect it pins: `MAX_CONCURRENT_UPLOADS` is a semaphore over how *many* uploads are
in flight, and nothing bounded how *long* one of them held its slot. `_bounded_stream`
raises when the ceiling arrives and never because it did not, and uvicorn applies no read
timeout to a request body. Four anonymous `Transfer-Encoding: chunked` POSTs that sent a
valid multipart part header and then dripped one byte a second held all four slots
indefinitely; measured against the running stack, the slow clients were still holding
after 45 seconds and a legitimate upload was refused with 503.

**Both halves are asserted together on purpose.** A deadline that fires while the service
stays wedged fixes nothing, so the probe requires the slow clients to be refused *and* a
concurrent legitimate upload to be accepted in the same run.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from pathlib import Path

import pymupdf
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from stepkit_api.main import create_app
from stepkit_api.routers import guides
from stepkit_api.settings import ApiSettings
from stepkit_core.settings import Settings as CoreSettings
from stepkit_core.settings import repository_root
from stepkit_core.store.session import create_engine

pytestmark = pytest.mark.integration

#: Its own database. These tests truncate, and sharing a schema with `apps/api/tests`
#: would make either suite's failures depend on the other's ordering.
AVAILABILITY_DATABASE = "stepkit_upload_availability"

BOUNDARY = "----stepkit-availability-probe"
CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"

#: Everything up to the first file byte: a well-formed part header the parser accepts, so
#: the request is refused for being slow and not for being malformed.
PART_HEADER = (
    f"--{BOUNDARY}\r\n"
    'Content-Disposition: form-data; name="file"; filename="manual.pdf"\r\n'
    "Content-Type: application/pdf\r\n\r\n"
).encode()

CLOSING = f"\r\n--{BOUNDARY}--\r\n".encode()

#: The upload limit this probe's application is configured with. Small, because the
#: deadline is derived from it and a 25 MiB limit at a believable floor rate is a
#: hundred-second test. Still comfortably larger than `build_pdf`'s output.
PROBE_UPLOAD_LIMIT = 64 * 1024

#: The grace the slow clients are judged after, once the floor rate below is patched.
#: Short enough that the probe costs a fraction of a second, and still an order of
#: magnitude above the scheduling jitter of four concurrent ASGI requests.
PROBE_GRACE_SECONDS = 0.25

#: The patched floor. One byte per 50 ms is 20 B/s, so a dripping client falls below
#: this a fraction of a second after the grace runs out, while the part header alone
#: keeps it above for the first moments -- the same crossing the real constants produce,
#: at a scale a test can wait for.
PROBE_FLOOR_BYTES_PER_SECOND = 1024

#: How often the dripping client sends its one byte.
PROBE_DRIP_SECONDS = 0.05

#: How long the test itself will wait for a response before calling the service hung.
#: Without it, deleting the deadline under test would make this module hang rather than
#: fail, and a test that cannot go red is not a test.
RESPONSE_DEADLINE_SECONDS = 15.0


def build_pdf() -> bytes:
    """A real, self-authored one-page PDF (D-010: nothing copyrighted is committed)."""
    document = pymupdf.open()
    page = document.new_page(width=612, height=792)
    page.insert_text((72, 144), f"availability probe {uuid.uuid4()}", fontsize=24)
    data: bytes = document.tobytes()
    document.close()
    return data


@pytest.fixture(scope="session")
def availability_database_url(migrated_database_factory: Callable[[str], str]) -> str:
    return migrated_database_factory(AVAILABILITY_DATABASE)


@pytest.fixture
async def availability_engine(availability_database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(availability_database_url)
    try:
        async with engine.begin() as connection:
            # Before, not after: a failed test leaves its rows there to be read.
            await connection.execute(text("TRUNCATE TABLE guides CASCADE"))
            await connection.execute(text("TRUNCATE TABLE jobs"))
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def availability_app(availability_database_url: str, tmp_path: Path) -> FastAPI:
    """The real application, built by `create_app`, with no part of it faked."""
    settings = ApiSettings(
        database_url=SecretStr(availability_database_url),
        max_upload_bytes=PROBE_UPLOAD_LIMIT,
        core=CoreSettings(
            repository_root=repository_root(),
            blob_store_path=tmp_path / "blobs",
            vlm_fixture_path=tmp_path / "vlm",
            hosted_vlm_spend_cap_usd=Decimal("0.00"),
        ),
    )
    return create_app(settings)


@pytest.fixture
async def availability_client(
    availability_app: FastAPI, availability_engine: AsyncEngine
) -> AsyncIterator[AsyncClient]:
    async with (
        availability_app.router.lifespan_context(availability_app),
        AsyncClient(
            transport=ASGITransport(app=availability_app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as http,
    ):
        yield http


@pytest.fixture
def impatient_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scale the floor rate and its grace down, leaving the rule itself alone.

    The rate and the grace are what the rule is *made of*, so patching them exercises the
    arithmetic a deployment runs. Patching a deadline instead would leave that arithmetic
    unexercised and make the probe assert something the service does not do.
    """
    monkeypatch.setattr(guides, "UPLOAD_READ_GRACE_SECONDS", PROBE_GRACE_SECONDS)
    monkeypatch.setattr(guides, "MIN_UPLOAD_BYTES_PER_SECOND", PROBE_FLOOR_BYTES_PER_SECOND)


async def _dripping_body() -> AsyncIterator[bytes]:
    """A valid part header, then one byte at a time until somebody stops asking.

    The header is well-formed on purpose: the request has to be refused for being slow
    and not for being malformed. Bounded so a broken run ends rather than hangs, and the
    bound is far beyond the refusal under test, so reaching it is itself a failure the
    assertions report.
    """
    yield PART_HEADER + b"%PDF-"
    for _ in range(int(RESPONSE_DEADLINE_SECONDS / PROBE_DRIP_SECONDS)):
        await asyncio.sleep(PROBE_DRIP_SECONDS)
        yield b"A"


async def _silent_body() -> AsyncIterator[bytes]:
    """A complete set of headers and a body that never starts.

    The floor is checked when a chunk arrives, so this shape produces no iteration for it
    to run in -- which is what `UPLOAD_IDLE_SECONDS` is for, and is why the floor alone
    would not be a bound on how long a slot is held.
    """
    await asyncio.sleep(RESPONSE_DEADLINE_SECONDS)
    yield PART_HEADER


async def _slow_upload(client: AsyncClient, body: AsyncIterator[bytes]) -> int | None:
    """The status a slow client is given, or `None` if it was never answered."""
    try:
        async with asyncio.timeout(RESPONSE_DEADLINE_SECONDS):
            response = await client.post(
                "/guides", content=body, headers={"Content-Type": CONTENT_TYPE}
            )
    except TimeoutError:
        return None
    return response.status_code


async def _legitimate_upload(client: AsyncClient, pdf: bytes) -> Response:
    return await client.post(
        "/guides",
        content=PART_HEADER + pdf + CLOSING,
        headers={"Content-Type": CONTENT_TYPE},
    )


async def test_dripping_clients_are_refused_and_do_not_take_the_endpoint_down_with_them(
    availability_client: AsyncClient, impatient_floor: None
) -> None:
    """`MAX_CONCURRENT_UPLOADS` dripping clients get 408 and a real upload still gets 202.

    The two assertions are one property, which is why they are in one test. Refusing the
    dripping clients while the service stayed unavailable would be a rule that fires and
    fixes nothing; accepting the legitimate upload while the dripping ones were still in
    flight would mean the slot bound had simply been removed.

    This test fails if the floor-rate check is taken out of `_bounded_stream`: the
    dripping clients then hold their slots until the outer deadline, which at this
    probe's settings is far beyond `RESPONSE_DEADLINE_SECONDS`, so `_slow_upload` returns
    `None` and the legitimate upload is refused 503 for want of a slot -- which is what
    was measured against the running stack before the fix.
    """
    pdf = build_pdf()

    slow = [
        asyncio.create_task(_slow_upload(availability_client, _dripping_body()))
        for _ in range(guides.MAX_CONCURRENT_UPLOADS)
    ]
    # Long enough for all four to be inside the handler holding a slot, short enough
    # that none of them has yet fallen below the floor.
    await asyncio.sleep(PROBE_GRACE_SECONDS / 2)
    accepted = await _legitimate_upload(availability_client, pdf)
    refused = await asyncio.gather(*slow)

    assert accepted.status_code == 202, (
        f"a legitimate upload got {accepted.status_code} while {len(slow)} clients were "
        f"dripping: {accepted.text}"
    )
    assert refused == [408] * guides.MAX_CONCURRENT_UPLOADS, (
        f"dripping clients were answered {refused}; `None` means the request was never "
        "answered at all, which is the slot being held indefinitely"
    )


async def test_the_idle_bound_answers_a_body_that_never_starts(
    availability_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The floor only runs when a chunk arrives, so silence needs a bound of its own.

    A client whose headers are complete and whose body never begins produces no iteration
    of `_bounded_stream`'s loop at all, so the floor rate -- the rule that catches a
    dripping client in a fraction of a second -- never executes for it. `anext` carries
    its own idle bound for exactly this shape.

    **The outer deadline is pushed out of reach on purpose.** Both bounds can answer this
    request, and a probe that let either one do it would stay green when the one it names
    was deleted; that was observed, by planting, before this test took its present form.
    The floor rate is set to one byte a second, which makes
    `upload_read_timeout_seconds` return hours, leaving the idle bound as the only thing
    that can produce an answer.

    This test fails if `asyncio.timeout(UPLOAD_IDLE_SECONDS)` is dropped from the read in
    `_bounded_stream`: nothing then answers inside `RESPONSE_DEADLINE_SECONDS` and
    `_slow_upload` returns `None`.
    """
    monkeypatch.setattr(guides, "UPLOAD_IDLE_SECONDS", 0.5)
    monkeypatch.setattr(guides, "MIN_UPLOAD_BYTES_PER_SECOND", 1)
    assert guides.upload_read_timeout_seconds(PROBE_UPLOAD_LIMIT) > RESPONSE_DEADLINE_SECONDS

    refused = await _slow_upload(availability_client, _silent_body())

    assert refused == 408, (
        f"a client that sent no body at all was answered {refused}; `None` means it was "
        "never answered, which is a slot held for nothing"
    )


async def test_the_outer_deadline_answers_a_read_that_makes_no_progress(
    availability_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backstop around the whole read, with the two inner bounds pushed out of reach.

    `upload_read_timeout_seconds` covers what the chunk loop cannot see: the parser's own
    work and the read back out of the spooled file, where there are no chunks and so no
    progress to measure. A stalled body is the only shape a test can construct for it
    from the outside, so the idle bound is set beyond the test's own patience and the
    floor is set to a rate nothing can meet, leaving the deadline as the only answer.

    This test fails if `asyncio.timeout(upload_read_timeout_seconds(limit))` is taken off
    the read in `upload_guide` -- which was verified by planting exactly that, and which
    the two tests above do *not* catch, because each of them has a nearer bound that
    answers first.
    """
    monkeypatch.setattr(guides, "UPLOAD_IDLE_SECONDS", RESPONSE_DEADLINE_SECONDS * 4)
    monkeypatch.setattr(guides, "UPLOAD_READ_GRACE_SECONDS", 0.5)
    monkeypatch.setattr(guides, "MIN_UPLOAD_BYTES_PER_SECOND", 10**9)
    assert guides.upload_read_timeout_seconds(PROBE_UPLOAD_LIMIT) < RESPONSE_DEADLINE_SECONDS

    refused = await _slow_upload(availability_client, _silent_body())

    assert refused == 408, (
        f"a stalled read was answered {refused}; `None` means the handler waited on it "
        "with no bound of its own"
    )


def test_a_client_sending_at_the_floor_rate_has_time_to_send_the_whole_limit() -> None:
    """The deadline is derived from the limit, so raising the limit cannot refuse a
    conforming client.

    Asserting the formula back would restate the code. The property is the one a
    deployment depends on: a client sending the largest body this endpoint accepts, at
    the slowest rate it tolerates, must finish inside the deadline. A fixed deadline
    cannot hold that across a `MAX_UPLOAD_BYTES` change, which is the "one number in two
    files" shape this milestone is remediating elsewhere.

    This test fails if `upload_read_timeout_seconds` is replaced by a constant: at the
    committed 25 MiB limit the floor rate needs just over 100 seconds, so any constant
    small enough to be useful against a slow client is too small for a conforming one.
    """
    for limit in (1024, 25 * 1024 * 1024, 64 * 1024 * 1024):
        ceiling = limit + guides.MULTIPART_ENVELOPE_ALLOWANCE
        needed = ceiling / guides.MIN_UPLOAD_BYTES_PER_SECOND

        allowed = guides.upload_read_timeout_seconds(limit)

        assert allowed >= needed, (
            f"a client at the {guides.MIN_UPLOAD_BYTES_PER_SECOND} B/s floor needs "
            f"{needed:.1f}s to send {ceiling} bytes, and is allowed {allowed:.1f}s"
        )
