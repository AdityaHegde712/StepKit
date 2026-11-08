"""Upload and status: the one endpoint that takes bytes from a stranger (AC1-AC3).

**The upload and the first job share one transaction, and that is the whole of AC1.**
`GuideRepository.create` and `enqueue_stage` are both built on the handler's session and
neither commits (D-015.5), so the single `async with db.begin()` below is what makes
"a guide exists" and "a job exists to process it" one fact. Written as two blocks -- or
with a commit between them -- the window in the middle is a guide nothing will ever pick
up: no error, no retry, no worker log line, and a reviewer waiting forever on a status
that will not move. That is the lost wakeup P0-06 AC5 named, arriving through the front
door instead.

The blob is written **before** the transaction, deliberately. It is content-addressed
(D-011/D-015.4), so a rolled-back upload leaves a file no row references and a later
upload of the same bytes reuses it -- which is why D-020 already accepts orphan blobs
rather than deleting on failure: another guide may reference identical content. The
invariant that matters is the one AC1 states, and it is about rows: never a guide without
a job.

**Three refusals, three distinct causes, in widening order of cost (AC2).**

1. `Content-Length` over the limit -> `413`, before the body is read at all. This is the
   cheap half: a well-behaved client tells us how much it is about to send, and we can
   say no for the price of a header.
2. The body exceeding the limit while the multipart parser streams -> `413`. The header
   is a claim, not a fact: a client may omit it (chunked transfer) or understate it. The
   parser is given the same bound, so the overrun is refused as it arrives rather than
   after 25 MB has been spooled.
3. The part's declared type not being `application/pdf` -> `415`; the first bytes not
   being `%PDF-` -> `422`. Separate checks because they are separate lies, and the second
   is the one that matters: without it a renamed ZIP is stored, queued, and fails three
   stages later against a guide whose uploader was told it was accepted.

4. The body not arriving fast enough to be worth a slot -> `408`. The three above bound
   what a request may *contain*; this one bounds what it may *occupy*. An upload that
   sends a valid part header and then drips is refused on a deadline derived from the
   size it is allowed to send, because `MAX_CONCURRENT_UPLOADS` counts requests and can
   see nothing about how long one of them lasts.

Nothing is stored before all five pass. A refusal that has already written to the blob
store is an unauthenticated write primitive with a 4xx on it (D-021).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from stepkit_api.deps import resources, session
from stepkit_core.adapters.ingest.pdf import SOURCE_CONTENT_TYPE
from stepkit_core.domain import Guide, GuideStatus, generate_public_slug
from stepkit_core.pipeline.runner import enqueue_stage, publishable_summary
from stepkit_core.pipeline.stages import FIRST_STAGE, STAGE_SUCCESSOR
from stepkit_core.store.repositories import GuideRepository

__all__ = [
    "GuideStatusResponse",
    "UploadAccepted",
    "current_stage",
    "router",
    "upload_read_timeout_seconds",
]

logger = logging.getLogger(__name__)

router = APIRouter(tags=["guides"])


def _refuse(code: int, detail: str, reason: str, **headers: str) -> HTTPException:
    """Build a refusal and record that it happened, by a fixed reason token.

    **Nothing a caller sent is logged.** The token is chosen here from a closed set, so
    the line cannot be forged by a filename, a content type or a multipart boundary --
    CR/LF and ANSI escapes in attacker-chosen strings are two of the five leaks
    `docs/LESSONS.md` L-003 records, and a log line is where they land.

    It exists because SEC1's exploitation loop is upload, poll, read, and step one left
    no trace at all: a 4xx on this route was invisible to anything an operator could
    look at afterwards. `reason` is `extra` rather than interpolated so a structured
    sink (P0-11 AC4) can count by it.
    """
    logger.warning(
        "upload refused (%s) with %d", reason, code, extra={"reason": reason, "status_code": code}
    )
    return HTTPException(code, detail, headers=headers or None)


#: The multipart field the client puts the document in.
UPLOAD_FIELD: Final = "file"

#: How many uploads this service will have in flight at once.
#:
#: `await upload.read()` materialises the whole body, and `blobs.put(data, ...)` holds
#: the same bytes again while it hashes and writes them -- so one upload at the 25 MiB
#: limit is ~50 MiB resident, on top of whatever starlette's `SpooledTemporaryFile` has
#: not yet flushed to disk. Unbounded, that is a memory-exhaustion primitive for an
#: anonymous caller: the request is cheap to send and expensive to hold.
#:
#: Four, because four is ~200 MiB of worst-case resident bytes, which fits inside the
#: 512 MiB a free-tier container gets (D-012) with room for the interpreter, the pool
#: and PyMuPDF's closure. It is a constant and not a setting for D-021.1's reason: what
#: a deployment will spend on an anonymous request is a decision with a test attached,
#: not a knob somebody raises during an incident.
#:
#: It bounds resident bytes and nothing else. What bounds the *time* a slot is held is
#: `upload_read_timeout_seconds` below, and the two are separate because they answer
#: separate questions -- see that constant's note for the attack that proved it.
MAX_CONCURRENT_UPLOADS: Final = 4

#: How long a caller waits for a slot before being told to come back. Short on purpose:
#: a long queue is the same memory problem with the connections held open as well, and
#: a 503 with `Retry-After` is an answer a client can act on.
UPLOAD_SLOT_WAIT_SECONDS: Final = 2.0

#: The floor rate an upload must sustain while it holds a slot, in bytes per second.
#:
#: **`MAX_CONCURRENT_UPLOADS` bounds how many uploads are in flight and can see nothing
#: about how long one of them lasts.** `_bounded_stream` raised only once the ceiling had
#: actually arrived and never because it had not, and uvicorn applies no read timeout to
#: a request body -- so four anonymous `Transfer-Encoding: chunked` POSTs that sent a
#: valid part header and then dripped one byte a second held all four slots for as long
#: as they liked, and every other caller got the 503 above. Measured against the running
#: stack: the slow clients were still holding after 45 s and a legitimate upload was
#: refused. A semaphore chosen to make the *memory* bound tight was credited with
#: protecting *availability* -- a rule placed where it cannot see the property it governs.
#:
#: 128 KiB/s is 1 Mbit/s of goodput: the floor a usable mobile uplink meets and an order
#: of magnitude under any fixed line, so it refuses no upload a real client makes. It is
#: five orders of magnitude above the drip that costs an attacker nothing to hold.
MIN_UPLOAD_BYTES_PER_SECOND: Final = 128 * 1024

#: How long a client is not judged on its rate at all. TCP slow start and any TLS
#: handshake in front of this service happen inside it, and it is also the permanent
#: cushion the floor is measured with -- at the rate above it is 256 KiB of credit a
#: conforming client never has to earn back.
UPLOAD_READ_GRACE_SECONDS: Final = 2.0

#: How long the body may deliver *nothing* before the slot is taken back.
#:
#: The floor is checked when a chunk arrives, so it cannot see a client that sends none:
#: a request whose headers are complete and whose body never starts produces no iteration
#: at all. Ten seconds of total silence is a connection that has gone away, not a slow
#: one.
UPLOAD_IDLE_SECONDS: Final = 10.0

#: What every PDF starts with, per ISO 32000-1 7.5.2. Five bytes, read before anything
#: parses the file: `PdfIngestor` is a C library over a stranger's input (D-022's ML
#: closure sits behind it), so the cheapest possible check runs first.
PDF_MAGIC: Final = b"%PDF-"

#: `Content-Length` covers the multipart envelope -- boundaries, part headers, CRLFs --
#: as well as the file, so comparing it directly against the limit would refuse a
#: legitimate document of exactly the maximum size. The slack is generous enough for any
#: envelope and far too small to matter against the limit itself; the exact bound is
#: enforced on the body, where it can be exact.
MULTIPART_ENVELOPE_ALLOWANCE: Final = 8 * 1024

#: Filename used when the client sends none, or sends one made entirely of characters a
#: label may not contain. A label is shown to a reviewer and is never joined to a path
#: (`domain/guide.py`), so the fallback is a plain name rather than an empty string.
FALLBACK_FILENAME: Final = "upload.pdf"
MAX_FILENAME_LENGTH: Final = 255

TOO_LARGE_DETAIL: Final = (
    "This file is larger than the upload limit. Split the manual, or compress it, and try again."
)
WRONG_TYPE_DETAIL: Final = "Upload a PDF. This request declared a different content type."
NOT_A_PDF_DETAIL: Final = (
    "This file is named like a PDF but does not begin like one. Check that it was not "
    "renamed from another format, and upload the original."
)
MISSING_FILE_DETAIL: Final = f"Attach the manual as a multipart field named {UPLOAD_FIELD!r}."
MALFORMED_UPLOAD_DETAIL: Final = (
    "This upload could not be read as a multipart form. Send the file as a single "
    f"multipart field named {UPLOAD_FIELD!r}."
)
NO_SUCH_GUIDE_DETAIL: Final = "No such guide."
BUSY_DETAIL: Final = "This service is handling as many uploads as it can. Try again shortly."
SLOW_UPLOAD_DETAIL: Final = (
    "This upload did not arrive quickly enough and was cancelled. Check the connection, "
    "then send the file again."
)


class UploadAccepted(BaseModel):
    """202's body. Two fields: what was created, and where it starts."""

    model_config = ConfigDict(extra="forbid")

    guide_id: uuid.UUID
    status: GuideStatus


class GuideStatusResponse(BaseModel):
    """AC3's body, and deliberately narrower than `Guide`.

    D-001 ships no authentication, so this is a public response. Returning the domain
    model would publish `source_blob_key` -- the content address `LocalBlobStore` serves
    at `/blobs/<key>` -- to anyone holding a guide id, which is a document nobody
    approved for publication.

    **`last_error` is projected, not passed through (SEC1, SEC2, D-026).** The column
    carries the exception's own message and up to eight `basename:lineno in function`
    frames, and this response is unauthenticated: a chained driver failure's `str()`
    reaches it carrying the database host, its port, the statement and another uploader's
    bound parameters, none of which is a URL or an absolute path and none of which the
    redactor in `summarise_failure` can therefore see. `publishable_summary` returns the
    headline `summarise_failure` *constructed* -- the author's own sentence for a
    user-facing failure, otherwise the exception class and an opaque `error_id`.

    It is a projection and never a second sanitising pass. A second pass would be a
    fourth denylist over the value three denylists have already leaked, which is the
    reasoning `docs/LESSONS.md` L-003 exists to stop. The frames stay in the column,
    where an operator reads them -- and in the log line the runner writes against the
    same `error_id`, which is how a reporter quoting that id gets a diagnosis.
    """

    model_config = ConfigDict(extra="forbid")

    guide_id: uuid.UUID
    status: GuideStatus
    #: The stage the pipeline is driving this guide into; `null` when there is none.
    stage: GuideStatus | None
    last_error: str | None = Field(default=None, max_length=2000)


def current_stage(status: GuideStatus) -> GuideStatus | None:
    """The stage a guide in `status` is being driven into, or `None`.

    Read off `STAGE_SUCCESSOR` rather than stored, so this and the queue cannot disagree
    about the pipeline's order -- a second table would be the drift D-015.3 refuses by
    name.

    `RECEIVED` is not in that mapping (nothing produces it; an upload creates it), so
    `FIRST_STAGE` answers for it. `DRAFTED` maps to `None` because publishing is a human
    action and not a stage (D-017.2). `FAILED` and `PUBLISHED` are `None` because there
    is nothing to report: `set_status` overwrites the pre-failure status (D-017.1), so a
    failed guide genuinely does not record where it was.
    """
    if status is GuideStatus.RECEIVED:
        return FIRST_STAGE
    return STAGE_SUCCESSOR.get(status)


def _refuse_oversized_content_length(request: Request, limit: int) -> None:
    """Reject on the header, before a byte of body is read (AC2's cheap half).

    A missing, non-numeric or understated header falls through to the streaming bound,
    which is exact. This is an optimisation of the refusal, never the refusal itself --
    which is why the streaming check below is not conditional on the header's absence.
    """
    declared = request.headers.get("content-length")
    if declared is None or not declared.isdigit():
        return
    if int(declared) > limit + MULTIPART_ENVELOPE_ALLOWANCE:
        raise _refuse(
            status.HTTP_413_CONTENT_TOO_LARGE, TOO_LARGE_DETAIL, "content_length_over_limit"
        )


def _safe_filename(raw: str | None) -> str:
    """A plain label for a filename chosen by whoever uploaded the file.

    `Guide.source_filename` already refuses path separators, control characters and
    whitespace-only values (D-014.3), and that validator stays the authority. This
    function exists so a hostile or empty name is a 202 with a boring label rather than a
    500 from a `ValidationError` -- the model guards the data, this guards the response
    code.
    """
    if raw is None:
        return FALLBACK_FILENAME
    cleaned = "".join(
        character for character in raw if character.isprintable() and character not in "/\\"
    ).strip()
    return cleaned[:MAX_FILENAME_LENGTH] or FALLBACK_FILENAME


def upload_read_timeout_seconds(limit: int) -> float:
    """The outer bound on one read, derived from the bound the body is allowed to fill.

    **Derived, never a second constant.** `max_upload_bytes` is a setting (D-024), so a
    fixed deadline would be one number living in two places with nothing relating them:
    raise the limit and the deadline silently starts refusing documents this service
    still advertises as acceptable, and no test could see it. Expressed through the rate
    floor, the deadline moves with the limit and the relation is itself assertable.

    **It is the backstop and not the mechanism.** A slow *body* is caught by the floor
    inside `_bounded_stream`, in seconds, because that is the only place that can see
    bytes arriving; a body that never starts is caught by `UPLOAD_IDLE_SECONDS`. What is
    left for this one is everything in `_read_upload` that is not the stream -- the
    parser's own work and the read back out of the spooled file -- where there are no
    chunks to count and so no progress to measure.
    """
    ceiling = limit + MULTIPART_ENVELOPE_ALLOWANCE
    return UPLOAD_READ_GRACE_SECONDS + ceiling / MIN_UPLOAD_BYTES_PER_SECOND


class _UploadTooSlow(Exception):  # noqa: N818 - suffix-free, as the rest of the family is
    """Raised from inside the body stream when the client stops paying for its slot.

    Private, and distinct from `_UploadTooLarge` for the same reason that one is private:
    both are raised inside an async generator the multipart parser is iterating, and
    "this body is too big", "this body is too slow" and "this body is malformed" are
    three different answers, owed three different refusals.
    """


class _UploadTooLarge(Exception):  # noqa: N818 - suffix-free, as the rest of the family is
    """Raised from inside the body stream when the request exceeds the envelope bound.

    A private type and not `HTTPException`, because it is raised inside an async
    generator the multipart parser is iterating: it has to be distinguishable from the
    parser's own failures, which mean "this body is malformed" and not "this body is
    too big".
    """


async def _bounded_stream(request: Request, ceiling: int) -> AsyncGenerator[bytes, None]:
    """`request.stream()`, cut off the moment the body passes `ceiling`.

    **This is where AC2's 413 is actually enforced, and it has to be here.** Starlette's
    `max_part_size` bounds only *non-file* parts (`formparsers.MultiPartParser.on_part_data`
    takes the `self._current_part.file is None` branch for those); a part carrying a
    filename is streamed into a `SpooledTemporaryFile` with no bound at all. So the
    obvious implementation -- hand `max_part_size` the upload limit and trust it --
    accepts an unbounded file write from an anonymous caller, and the only thing that
    would ever notice is a `len(data)` check *after* the whole body is on disk.

    Counting the body instead bounds every part, every field and the envelope together,
    with no dependency on which branch the parser takes. The ceiling is the upload limit
    plus the envelope allowance, so a document of exactly the maximum size still arrives
    intact.

    **The second bound is on rate, and it is here for the same reason the first one is.**
    A size ceiling can only fire once the bytes have arrived; it says nothing at all about
    a client that never sends them. This loop is the one place that sees each chunk as it
    lands, so it is the only place a floor rate can be enforced -- and a floor is what
    turns "how many uploads" into "how long one of them may last", which is the property
    `MAX_CONCURRENT_UPLOADS` was wrongly credited with holding. `anext` is driven by hand
    rather than by `async for` so that each read carries its own idle bound: a body that
    stops arriving altogether produces no chunk, and a rule that only runs on arrival
    would wait for it forever.
    """
    started = time.monotonic()
    received = 0
    chunks = request.stream().__aiter__()
    while True:
        try:
            async with asyncio.timeout(UPLOAD_IDLE_SECONDS):
                chunk = await anext(chunks)
        except StopAsyncIteration:
            return
        except TimeoutError as exc:
            raise _UploadTooSlow from exc
        received += len(chunk)
        if received > ceiling:
            raise _UploadTooLarge
        owed = MIN_UPLOAD_BYTES_PER_SECOND * (
            time.monotonic() - started - UPLOAD_READ_GRACE_SECONDS
        )
        if received < owed:
            raise _UploadTooSlow
        yield chunk


async def _read_upload(request: Request, limit: int) -> tuple[bytes, str]:
    """The validated bytes and the label to store them under, or an `HTTPException`.

    The parser is constructed here rather than reached through `request.form()` because
    the stream has to be wrapped before it is handed over -- `Request.form` builds its
    own parser over its own stream, so there is no seam to put the bound in. The
    `max_files`/`max_fields` pins are kept for what they do cover: this endpoint takes
    one document, and a form with ten thousand empty fields is free work for an
    anonymous caller.
    """
    parser = MultiPartParser(
        request.headers,
        _bounded_stream(request, limit + MULTIPART_ENVELOPE_ALLOWANCE),
        max_files=1,
        max_fields=1,
        max_part_size=limit,
    )
    try:
        form = await parser.parse()
    except _UploadTooLarge as exc:
        raise _refuse(
            status.HTTP_413_CONTENT_TOO_LARGE, TOO_LARGE_DETAIL, "body_over_limit"
        ) from exc
    except _UploadTooSlow as exc:
        raise _refuse(
            status.HTTP_408_REQUEST_TIMEOUT, SLOW_UPLOAD_DETAIL, "upload_below_floor_rate"
        ) from exc
    except MultiPartException as exc:
        # The envelope itself is malformed, which is a different fault from an oversized
        # one -- the size bound above always fires first, because the body is at least as
        # large as any part in it. The parser's own message is discarded rather than
        # forwarded: it names the engine, which is a fingerprinting primitive (D-021.3).
        raise _refuse(
            status.HTTP_400_BAD_REQUEST, MALFORMED_UPLOAD_DETAIL, "malformed_multipart"
        ) from exc
    try:
        upload = form.get(UPLOAD_FIELD)
        if not isinstance(upload, UploadFile):
            raise _refuse(
                status.HTTP_422_UNPROCESSABLE_CONTENT, MISSING_FILE_DETAIL, "missing_file_field"
            )
        declared = (upload.content_type or "").split(";")[0].strip().lower()
        if declared != SOURCE_CONTENT_TYPE:
            raise _refuse(
                status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, WRONG_TYPE_DETAIL, "wrong_content_type"
            )
        data = await upload.read()
        filename = _safe_filename(upload.filename)
    finally:
        await form.close()
    if len(data) > limit:
        # The exact bound. The stream ceiling above carries the envelope allowance, so
        # a body between `limit` and `limit + allowance` arrives whole and is refused
        # here -- which is as early as it can be refused, because a document one byte
        # over the limit cannot be distinguished from a legal one until it has arrived.
        raise _refuse(status.HTTP_413_CONTENT_TOO_LARGE, TOO_LARGE_DETAIL, "body_over_limit_exact")
    if not data.startswith(PDF_MAGIC):
        raise _refuse(status.HTTP_422_UNPROCESSABLE_CONTENT, NOT_A_PDF_DETAIL, "not_a_pdf")
    return data, filename


@router.post(
    "/guides",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=UploadAccepted,
    summary="Accept a PDF manual and queue it for processing",
)
async def upload_guide(
    request: Request, db: Annotated[AsyncSession, Depends(session)]
) -> UploadAccepted:
    """Store the manual, create the guide, queue its first stage. 202, not 201.

    The resource is not finished when this returns -- a worker has not touched it -- so
    202 is the honest code and `GET /guides/{id}` is where the caller watches it happen.

    Taking `Request` rather than FastAPI's `UploadFile` parameter is what makes AC2's
    413 affordable: with an `UploadFile` parameter the body is already parsed and spooled
    by the time the handler runs, so the limit could only be applied to bytes we had
    agreed to receive.
    """
    service = resources(request)
    limit = service.settings.max_upload_bytes
    # Outside the slot, deliberately: refusing on the header costs no memory at all, so
    # making it wait for a slot would let a flood of obviously-oversized requests queue
    # behind legitimate ones.
    _refuse_oversized_content_length(request, limit)
    try:
        await asyncio.wait_for(service.upload_slots.acquire(), UPLOAD_SLOT_WAIT_SECONDS)
    except TimeoutError as exc:
        raise _refuse(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            BUSY_DETAIL,
            "no_upload_slot",
            **{"Retry-After": "5"},
        ) from exc
    try:
        # The deadline is inside the slot and wraps only the read, because the read is
        # the part a client controls the duration of. `blobs.put` below is local disk
        # over bytes already in hand, and the two inserts happen after the slot is
        # released -- a timeout around either of those would be a bound on this service's
        # own slowness, reported to the caller as their fault.
        async with asyncio.timeout(upload_read_timeout_seconds(limit)):
            data, filename = await _read_upload(request, limit)
        ref = await service.blobs.put(data, SOURCE_CONTENT_TYPE)
        # Dropped before the slot is, so the slot bounds what it claims to bound: `data`
        # would otherwise stay bound through both inserts and the response.
        del data
    except TimeoutError as exc:
        raise _refuse(
            status.HTTP_408_REQUEST_TIMEOUT, SLOW_UPLOAD_DETAIL, "upload_read_timeout"
        ) from exc
    finally:
        # Released before the transaction. The slot bounds *resident bytes*, and by here
        # there are none; holding it across the two inserts would make a slow database
        # look like an upload flood.
        service.upload_slots.release()
    guide = Guide(
        source_filename=filename,
        source_blob_key=ref.key,
        public_slug=generate_public_slug(),
    )
    # One transaction. See the module docstring: the alternative is a guide nothing will
    # ever process, reported to the uploader as success.
    async with db.begin():
        await GuideRepository(db).create(guide)
        await enqueue_stage(db, guide.id, FIRST_STAGE)
    return UploadAccepted(guide_id=guide.id, status=guide.status)


@router.get(
    "/guides/{guide_id}",
    response_model=GuideStatusResponse,
    summary="Where a guide has got to, and why it stopped",
)
async def read_guide(
    guide_id: uuid.UUID, db: Annotated[AsyncSession, Depends(session)]
) -> GuideStatusResponse:
    """AC3. Typed `uuid.UUID`, so a malformed id is refused before it becomes a query."""
    async with db.begin():
        guide = await GuideRepository(db).get(guide_id)
    if guide is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_GUIDE_DETAIL)
    return GuideStatusResponse(
        guide_id=guide.id,
        status=guide.status,
        stage=current_stage(guide.status),
        last_error=publishable_summary(guide.last_error),
    )
