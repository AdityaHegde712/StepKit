"""`POST /guides`: what lands in the database, and what never gets that far (AC1, AC2).

**AC1 is the one that fakes itself.** "Upload a PDF, then assert a guide row and a job
row exist" is green whether the two writes share a transaction or not -- it exercises the
path where nothing fails, which is the only path where the question does not arise. The
property is about the *other* path, and it has two halves that no single probe can see:
the second write failing must take the first with it, and the first write failing must
leave nothing for the second to continue. Both are here, and each patches its half to
succeed and *then* raise, so the rollback is what the assertion is about rather than a
write that never happened. This is `test_pipeline.py`'s lost-wakeup pair and M2 finding
I4's shape.

**AC2 needs three distinct causes, not three ways of tripping the first check.** A `.txt`
file sent with its own content type is refused for the type; a genuinely oversized real
PDF is refused for its size; a file whose content type *and* extension are both
`application/pdf` and whose first bytes are not is refused for its contents. Each
fixture is built so that it would pass the other two checks -- otherwise the test proves
the order of the checks and nothing about the checks themselves.

**413 twice, because the header is not the body.** `Content-Length` is what a
well-behaved client sends and is what lets the service refuse 25 MB without reading it;
a client that omits it, or lies about it, is refused while the parser streams. Both are
asserted, and the first one asserts the body was *not* parsed, which is the whole claim.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pymupdf
import pytest
from fastapi import FastAPI, Request
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_api.routers import guides as guides_router
from stepkit_api.routers.guides import MAX_CONCURRENT_UPLOADS, MULTIPART_ENVELOPE_ALLOWANCE
from stepkit_api.settings import ApiSettings
from stepkit_core.domain import GuideStatus
from stepkit_core.pipeline.runner import enqueue_stage
from stepkit_core.store.repositories import GuideRepository

pytestmark = pytest.mark.integration

PDF = "application/pdf"

#: `starlette.formparsers.MultiPartParser`'s own default, which this service overrides.
STARLETTE_DEFAULT_PART_SIZE = 1024 * 1024


def _part(
    data: bytes, *, filename: str = "manual.pdf", content_type: str = PDF
) -> dict[str, tuple[str, bytes, str]]:
    """The one multipart part this endpoint takes, shaped for httpx's `files=`."""
    return {"file": (filename, data, content_type)}


async def _count(db: AsyncSession, table: str) -> int:
    """`begin()` explicitly: sessions do not autobegin (D-016.1), which is what turns a
    statement emitted outside a transaction into an error instead of a silent stall."""
    async with db.begin():
        return int((await db.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one())


# --------------------------------------------------------------------------- AC1


async def test_a_pdf_upload_is_accepted_with_the_guide_id_and_its_starting_status(
    client: AsyncClient, db: AsyncSession, make_pdf: Callable[..., bytes]
) -> None:
    """Fails if the endpoint stops returning 202, or stops naming the guide it made."""
    response = await client.post("/guides", files=_part(make_pdf()))

    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == {"guide_id", "status"}, body
    assert body["status"] == GuideStatus.RECEIVED.value
    async with db.begin():
        guide = await GuideRepository(db).get(uuid.UUID(str(body["guide_id"])))
    assert guide is not None, "the id in the response names no row"
    assert guide.status is GuideStatus.RECEIVED


async def test_an_accepted_upload_stores_the_bytes_and_queues_exactly_the_first_stage(
    client: AsyncClient,
    db: AsyncSession,
    blob_files: Callable[[], list[Path]],
    make_pdf: Callable[..., bytes],
) -> None:
    """Fails if the handler stops storing the source, or queues a stage other than the first."""
    data = make_pdf()
    response = await client.post("/guides", files=_part(data))
    guide_id = uuid.UUID(str(response.json()["guide_id"]))

    async with db.begin():
        guide = await GuideRepository(db).get(guide_id)
    assert guide is not None
    stored = [path for path in blob_files() if path.name == guide.source_blob_key]
    assert stored and stored[0].read_bytes() == data, "the stored blob is not the uploaded bytes"

    async with db.begin():
        rows = (await db.execute(text("SELECT guide_id, stage FROM jobs"))).all()
    assert [(row[0], row[1]) for row in rows] == [(guide_id, GuideStatus.RASTERIZED.value)]


async def test_a_failure_enqueueing_the_first_job_leaves_no_guide_row_behind(
    client: AsyncClient,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    make_pdf: Callable[..., bytes],
) -> None:
    """The second half of AC1's transaction fails after doing its work.

    Fails if the guide insert and the job insert stop sharing one transaction -- which is
    exactly what two `async with session.begin()` blocks, or a commit after the create,
    would do. Patching `enqueue_stage` to enqueue and *then* raise is deliberate: a patch
    that raised first would prove only that nothing ran, and the claim is that what ran
    was undone.
    """

    async def enqueue_then_fail(*args: object, **kwargs: object) -> object:
        # Enqueue for real first, so the assertion below is about the rollback and not
        # about a write that never happened.
        await enqueue_stage(*args, **kwargs)  # type: ignore[arg-type]
        raise RuntimeError("the queue went away after the insert")

    monkeypatch.setattr(guides_router, "enqueue_stage", enqueue_then_fail)

    response = await client.post("/guides", files=_part(make_pdf()))

    assert response.status_code == 500, response.text
    assert await _count(db, "guides") == 0, "a guide survived an upload that never got queued"
    assert await _count(db, "jobs") == 0, "the job insert was not rolled back with it"


async def test_a_failure_creating_the_guide_leaves_no_job_and_no_guide(
    client: AsyncClient,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    make_pdf: Callable[..., bytes],
) -> None:
    """The first half fails after its insert, which is the other shape of the same rule.

    Fails if the guide insert is committed before the job is queued, or if the job is
    queued outside the transaction that wrote the guide -- either leaves one of the two
    rows behind. The patched `create` performs the real insert first, so the assertion is
    about the rollback and not about an insert that never ran.
    """
    real = GuideRepository.create

    async def create_then_fail(self: GuideRepository, guide: object) -> object:
        await real(self, guide)  # type: ignore[arg-type]
        raise RuntimeError("the row went in and the connection then dropped")

    monkeypatch.setattr(GuideRepository, "create", create_then_fail)

    response = await client.post("/guides", files=_part(make_pdf()))

    assert response.status_code == 500, response.text
    assert await _count(db, "guides") == 0, "the guide insert was not rolled back"
    assert await _count(db, "jobs") == 0, "a job was queued for a guide that does not exist"


# --------------------------------------------------------------------------- AC2


async def test_a_text_file_sent_as_text_is_refused_as_an_unsupported_media_type(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Cause one of three: the declared type.

    The body is small and its extension is `.pdf`, so neither the size bound nor the
    filename can be what refuses it. Fails if the content-type check is dropped.
    """
    response = await client.post(
        "/guides",
        files=_part(b"these are assembly instructions, honest", content_type="text/plain"),
    )

    assert response.status_code == 415, response.text
    assert await _count(db, "guides") == 0


async def test_a_real_pdf_over_the_upload_limit_is_refused_as_too_large(
    client: AsyncClient, db: AsyncSession, api_settings: ApiSettings
) -> None:
    """Cause two of three: the size, proven on a document that is genuinely a PDF.

    The fixture is asserted to open and to have pages before it is uploaded, so "a real
    PDF over the limit" is a fact about the bytes rather than a claim in the test's name.
    The limit is the service's own, not one lowered for the test (D-021.2).

    Fails if the size bound is removed, or raised above `MAX_UPLOAD_BYTES`.
    """
    data = _oversized_pdf(api_settings.max_upload_bytes)
    document = pymupdf.open(stream=data, filetype="pdf")
    assert document.page_count > 0, "the oversize fixture is not a readable PDF"
    document.close()
    assert len(data) > api_settings.max_upload_bytes

    response = await client.post("/guides", files=_part(data))

    assert response.status_code == 413, response.text
    assert await _count(db, "guides") == 0


async def test_an_oversized_upload_is_refused_on_its_content_length_without_parsing_the_body(
    client: AsyncClient, api_settings: ApiSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """413 must not cost 25 MB of buffering.

    `Request.stream` is the only door the body comes through, so making it explode is
    how "not one byte was read" becomes observable rather than asserted. Fails if the
    `Content-Length` pre-check is removed and the handler falls back to reading first.
    """

    def forbidden(*args: object, **kwargs: object) -> AsyncIterator[bytes]:
        """Not a generator, and that is fine: calling it is already the failure.

        `Request.stream()` is called, not merely referenced, by the only code that reads
        the body, so raising on the call is what proves the body was never read.
        """
        raise AssertionError("the body was read despite an over-limit Content-Length")

    monkeypatch.setattr(Request, "stream", forbidden)

    # Past the header threshold, not merely past the limit: `Content-Length` covers the
    # multipart envelope as well as the file, so the pre-check carries a small slack and
    # the band just above the limit is deliberately left to the exact bound below.
    over = api_settings.max_upload_bytes + 4 * MULTIPART_ENVELOPE_ALLOWANCE
    response = await client.post("/guides", files=_part(b"%PDF-1.7\n" + b"x" * over))

    assert response.status_code == 413, response.text


async def test_an_upload_just_over_the_limit_is_refused_although_the_header_slack_admits_it(
    client: AsyncClient, db: AsyncSession, api_settings: ApiSettings
) -> None:
    """The band the `Content-Length` pre-check deliberately does not cover.

    A body of `limit + 1` carries a `Content-Length` inside the envelope slack, so the
    cheap check passes it through on purpose -- and the exact bound must still refuse
    it. Fails if the size bound is implemented only on the header, which would turn the
    slack into an 8 KB hole in the limit.
    """
    data = b"%PDF-1.7\n" + b"x" * api_settings.max_upload_bytes

    response = await client.post("/guides", files=_part(data))

    assert response.status_code == 413, response.text
    assert await _count(db, "guides") == 0


async def test_a_pdf_larger_than_the_parsers_default_part_size_is_still_accepted(
    client: AsyncClient, db: AsyncSession
) -> None:
    """The other side of the size bound, and the one a size test usually forgets.

    Every other probe here uses a few-kilobyte fixture, so a bound set an order of
    magnitude too low -- starlette's own 1 MiB part default, say -- would leave the whole
    file green while refusing every real illustrated manual with a 413 the uploader
    cannot act on. Fails if the stream ceiling or the part bound is lowered below the
    service's own limit.
    """
    data = _padded_pdf(3 * 1024 * 1024)
    assert len(data) > STARLETTE_DEFAULT_PART_SIZE

    response = await client.post("/guides", files=_part(data))

    assert response.status_code == 202, response.text
    assert await _count(db, "guides") == 1


async def test_an_oversized_upload_with_no_content_length_is_refused_while_it_streams(
    client: AsyncClient, db: AsyncSession, api_settings: ApiSettings
) -> None:
    """A client can omit `Content-Length`, so the header cannot be the only bound.

    An async iterator body makes httpx send `Transfer-Encoding: chunked` with no length
    at all, which is precisely the case the pre-check cannot see. The body offered is
    four times the limit, and the test records how much of it the service actually
    pulled.

    **That recorded number is the assertion that matters.** A 413 alone is satisfied by
    a handler that spools the whole 100 MB and then measures it, which is the shape AC2
    forbids. Fails if the stream ceiling is removed -- the generator would then run to
    completion and `offered == consumed`.
    """
    limit = api_settings.max_upload_bytes
    boundary = "stepkitboundary"
    head = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="manual.pdf"\r\n'
        f"Content-Type: {PDF}\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    offered = 4 * limit
    consumed = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal consumed
        yield head
        consumed += len(head)
        chunk = b"0" * 65536
        sent = 0
        while sent < offered:
            yield chunk
            sent += len(chunk)
            consumed += len(chunk)
        yield tail
        consumed += len(tail)

    response = await client.post(
        "/guides",
        content=body(),
        headers={"content-type": f"multipart/form-data; boundary={boundary}"},
    )

    assert response.status_code == 413, response.text
    assert "content-length" not in {key.lower() for key in response.request.headers}
    assert consumed <= limit + 2 * MULTIPART_ENVELOPE_ALLOWANCE + 65536, (
        f"the service read {consumed} bytes of a {offered}-byte body before refusing it"
    )
    assert await _count(db, "guides") == 0


async def test_a_file_that_claims_to_be_a_pdf_and_is_not_one_is_refused_as_unprocessable(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Cause three of three: the contents.

    Content type and extension are both correct and the body is far under the limit, so
    the only thing left to refuse is the magic. Fails if the magic-byte check is removed
    -- these bytes would then be stored and handed to the ingestor, which would fail
    three stages later against a guide the uploader was told was accepted.
    """
    response = await client.post("/guides", files=_part(b"PK\x03\x04 this is a zip file"))

    assert response.status_code == 422, response.text
    assert await _count(db, "guides") == 0


@pytest.mark.parametrize(
    ("label", "data", "content_type"),
    [
        ("wrong media type", b"not a pdf", "text/plain"),
        ("wrong magic bytes", b"PK\x03\x04 this is a zip file", PDF),
    ],
)
async def test_a_refused_upload_stores_no_blob_and_queues_no_job(
    client: AsyncClient,
    db: AsyncSession,
    blob_files: Callable[[], list[Path]],
    label: str,
    data: bytes,
    content_type: str,
) -> None:
    """A refusal that still wrote something is a refusal in name only.

    Fails if any check is moved to after the `BlobStore.put` -- the uploader would be
    told no while the bytes sat on disk, which is a free, unauthenticated write
    primitive (D-021).
    """
    response = await client.post("/guides", files=_part(data, content_type=content_type))

    assert response.status_code >= 400, label
    assert blob_files() == [], f"{label} left bytes on disk"
    assert await _count(db, "jobs") == 0, label


def _padded_pdf(size: int) -> bytes:
    """A readable PDF of at least `size` bytes."""
    return _oversized_pdf(size - (1 << 20))


def _oversized_pdf(limit: int) -> bytes:
    """A genuinely readable PDF larger than `limit`.

    The bulk is an embedded file of incompressible bytes, so the document stays a
    document -- it opens, it has a page -- rather than a valid header with padding after
    it, which would make the "real PDF" in this test's name untrue.
    """
    document = pymupdf.open()
    page = document.new_page(width=612, height=792)
    page.insert_text((72, 144), "Step 1", fontsize=24)
    document.embfile_add("ballast", _incompressible(limit + (1 << 20)))
    data: bytes = document.tobytes()
    document.close()
    return data


def _incompressible(size: int) -> bytes:
    """Deterministic bytes that no PDF filter can shrink. `os.urandom` would do too, but
    a fixed seed keeps a failure reproducible."""
    state = 0x9E3779B97F4A7C15
    out = bytearray()
    while len(out) < size:
        state = (state * 6364136223846793005 + 1442695040888963407) & 0xFFFFFFFFFFFFFFFF
        out += state.to_bytes(8, "little")
    return bytes(out[:size])


def test_the_upload_bound_is_the_http_edge_and_not_the_ingestor_backstop(
    app: FastAPI, api_settings: ApiSettings
) -> None:
    """Two numbers, on purpose.

    `MAX_UPLOAD_BYTES` bounds what an HTTP client may send; `MAX_PDF_BYTES` (64 MiB)
    bounds every other way bytes reach the stage, including a re-run of RASTERIZED long
    after the request is gone. Fails if either is changed to the other, which is the
    tidying-up that would silently remove one of the two bounds.
    """
    from stepkit_core.adapters.ingest.pdf import MAX_PDF_BYTES

    assert api_settings.max_upload_bytes == 25 * 1024 * 1024
    assert api_settings.max_upload_bytes < MAX_PDF_BYTES
    assert app is not None


# ------------------------------------------------- hardening: resident bytes and traces


async def test_the_upload_endpoint_admits_no_more_than_its_concurrency_bound(
    client: AsyncClient, app: FastAPI, make_pdf: Callable[..., bytes]
) -> None:
    """`await upload.read()` materialises the whole body and `blobs.put` holds it again.

    At the 25 MiB limit that is ~50 MiB resident per upload in flight, on top of
    starlette's spool, with no bound on how many are in flight at once -- which is a
    memory-exhaustion primitive for an anonymous caller on a free-tier host. The slots
    are what bound it, and a caller that cannot get one is told 503 rather than queued
    behind an unbounded wait.

    Red if the semaphore is removed or made unbounded: the third request then succeeds.
    """
    slots = app.state.resources.upload_slots
    assert not slots.locked(), "a previous request left every slot held"
    for _ in range(MAX_CONCURRENT_UPLOADS):
        await slots.acquire()
    try:
        response = await client.post("/guides", files=_part(make_pdf()))
    finally:
        for _ in range(MAX_CONCURRENT_UPLOADS):
            slots.release()

    assert response.status_code == 503, response.text
    assert response.headers.get("retry-after"), response.headers


async def test_a_refused_upload_leaves_a_log_line_naming_the_reason(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    """SEC1's exploitation loop is upload -> poll -> read, and nothing recorded step one.

    The reason is a fixed token, never the client's own bytes: a log line built from
    attacker input is log-line forgery, which is one of the five leaks L-003 records.

    Red if the logging is removed, or if the handler logs only the final 4xx and not the
    cause that produced it.
    """
    with caplog.at_level(logging.WARNING, logger=guides_router.__name__):
        response = await client.post("/guides", files=_part(b"PK\x03\x04 not a pdf"))

    assert response.status_code == 422, response.text
    reasons = [record.__dict__.get("reason") for record in caplog.records]
    assert "not_a_pdf" in reasons, caplog.records
    for record in caplog.records:
        assert "PK\x03\x04" not in record.getMessage(), record.getMessage()


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (_part(b"hello", content_type="text/plain"), "wrong_content_type"),
        ({"not_the_field": ("x.pdf", b"%PDF-1.7", PDF)}, "missing_file_field"),
    ],
)
async def test_every_upload_refusal_names_its_own_reason(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
    payload: dict[str, tuple[str, bytes, str]],
    expected: str,
) -> None:
    """Red if the reasons collapse into one token: a counter that cannot tell a renamed
    ZIP from a missing field cannot show an exploitation loop either."""
    with caplog.at_level(logging.WARNING, logger=guides_router.__name__):
        await client.post("/guides", files=payload)

    assert expected in [record.__dict__.get("reason") for record in caplog.records]
