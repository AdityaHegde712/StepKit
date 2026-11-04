"""`PdfIngestor`: the RASTERIZED stage's one v1 implementation (P0-07, D-002).

Every page of the uploaded PDF is rendered to PNG at 200 DPI and stored in the
`BlobStore`; the stage returns `Page` rows and persists nothing itself, because the
runner owns the transaction that replaces this stage's prior output (D-017, D-018).

**200 DPI is a decision, not a default.** PLAN.md 2.4 step 5 crops diagrams out of these
rasters in Phase 1, so the page image is the *source* for every later crop and cannot be
re-rendered more finely without re-running the stage. A US Letter page at 200 DPI is
1700x2200 -- fine detail in an exploded-view diagram survives a crop and a zoom on a
phone, and the PNG is tens of kilobytes.

**Pages are streamed, never accumulated (AC4).** One page is rendered, stored and
released before the next is rendered, so peak memory is one raster regardless of document
length -- an 11 MB pixmap for a Letter page, not 11 MB times the page count. The `del`
in the loop is load-bearing and has a probe: `test_no_page_raster_survives_into_the_next_page`
keeps a weak reference to each rendered page and fails if one is still resident when the
next begins.

**Every way a PDF can fail to rasterize becomes `UnprocessablePdf` (AC3).** The four
shapes that reach this adapter are an encrypted file, a corrupt file, one with no pages,
and one that opens cleanly and then lies about its structure -- a `/Count` the page tree
does not have, which makes `page_count` itself raise. The first two look nothing alike to
the library, and the zero-page case raises nothing at all: it simply yields no pages,
which would read as a successful stage producing an empty guide. The message is written
for a reviewer, not a developer: the library's own text stays in the `__cause__`, where a
local log handler can still see it, and never in the string that `summarise_failure` puts
in `Guide.last_error` and an API response (D-017.4). That claim is held up by
`UnprocessablePdf.user_facing`, the marker `summarise_failure` reads to stop walking the
chain -- before it existed this docstring was false, and the engine's type and its
version-specific line numbers reached the column.

**Everything an uploader controls is bounded (SEC1).** A PDF is a program, and this one
arrives from an unauthenticated upload. Four bounds, all raising `UnprocessablePdf` so
they speak the same user-facing vocabulary as the four shapes above:

* `MAX_PDF_BYTES`, checked the moment the source is fetched. The whole source stays
  resident for the entire ingest -- `data` is held by `document` until `close()` -- so
  "peak memory is one raster" above is understated by exactly the upload's size. This
  bound is what makes that acceptable.
* `MAX_PAGES`, checked before the first render, because page count multiplies everything.
* `MAX_PIXELS`, computed from `page.rect` and the DPI **before** `get_pixmap` allocates
  anything. A 520-byte file declaring `/MediaBox [0 0 6000 6000]` renders at 200 DPI to
  16667x16667 px -- 833 MB of samples, measured. MuPDF's own `FzErrorLimit` is not a
  substitute: it fires above that point, which is past the memory this worker has.
* `INGEST_TIMEOUT_SECONDS`, a wall clock over the whole ingest, because a document can
  sit just under the other three on every one of 500 pages and still cost minutes.

Without them the worker OOMs, loses its visibility-timeout claim (`ports/queue.py`), and
the next worker renders the same bomb.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import pymupdf

# Imported, never re-spelled: the literal lives in `domain/page.py` so the three layers
# that need it share one (D-023.5). It is deliberately **not** re-exported here -- an
# adapter that took it from this module would pull `pymupdf` and the D-022 ML closure in
# with it, which is what `adapters/layout/passthrough.py` used to do.
from stepkit_core.domain import PAGE_CONTENT_TYPE, Guide, Page
from stepkit_core.pipeline.runner import StageFn
from stepkit_core.ports import BlobRef, BlobStore, Ingestor
from stepkit_core.store.repositories import StageOutput, StageOutputRepository

__all__ = [
    "INGEST_TIMEOUT_SECONDS",
    "MAX_PAGES",
    "MAX_PDF_BYTES",
    "MAX_PIXELS",
    "RASTER_DPI",
    "SOURCE_CONTENT_TYPE",
    "PdfIngestor",
    "UnprocessablePdf",
    "rasterize_stage",
]

#: See the module docstring. Changing this invalidates every stored page raster, so a
#: change is a D-007 re-run of RASTERIZED for every guide, not a configuration tweak.
RASTER_DPI: Final = 200
SOURCE_CONTENT_TYPE: Final = "application/pdf"

# ---------------------------------------------------------------- bounds (SEC1)
#
# Every one of these bounds a value the uploader chooses. They are module constants and
# not settings for the same reason RASTER_DPI is (D-020.5): a deployment that needs a
# different bound is making a decision about what it will spend on an anonymous request,
# which is a code change with a test, not a knob.

#: The source bytes are held for the whole ingest (`data` lives until `document.close()`),
#: so this is the term the streaming docstring above does not cover: peak memory is one
#: raster *plus the upload*. 64 MiB keeps that sum inside AC4's 1 GB budget with room to
#: spare, and is well above any real assembly manual. P0-10 AC2 rejects at 25 MB on the
#: HTTP edge; this is the backstop for every other way bytes reach the stage.
MAX_PDF_BYTES: Final = 64 * 1024 * 1024
#: Page count multiplies every other cost, so it is bounded on its own rather than left
#: to the wall clock. The measured bomb was 2000 pages in 208 KB.
MAX_PAGES: Final = 500
#: Checked before `get_pixmap` allocates. Generous by an order of magnitude: a Letter page
#: at 200 DPI is 1700x2200 = 3.74 Mpx, and the relationship is asserted in the tests so
#: raising RASTER_DPI into this bound is a red test rather than a refused manual.
MAX_PIXELS: Final = 40_000_000
#: The backstop over everything above, in seconds. The 40-page working run takes 2.5 s.
INGEST_TIMEOUT_SECONDS: Final = 120.0

# Messages a reviewer reads in the UI. Each names what is wrong with *their* file and
# what to do about it; none names a library, a path, a type or a line number. They are
# module constants rather than inline literals so the test that forbids those leaks can
# be read against the same strings the adapter raises.
ENCRYPTED_MESSAGE: Final = (
    "This PDF is password-protected, so its pages cannot be read. "
    "Remove the password and upload it again."
)
CORRUPT_MESSAGE: Final = (
    "This file could not be read as a PDF. It may be damaged, or it may not be a PDF at all."
)
EMPTY_MESSAGE: Final = "This PDF contains no pages, so there is nothing to turn into a guide."
RENDER_FAILED_MESSAGE: Final = (
    "Page {ordinal} of this PDF could not be converted to an image. The file may be damaged."
)
TOO_LARGE_MESSAGE: Final = (
    "This PDF is too large to process. The limit is 64 MB; split the manual and upload it in parts."
)
TOO_MANY_PAGES_MESSAGE: Final = (
    "This PDF has too many pages to process. The limit is 500 pages; split the manual and "
    "upload it in parts."
)
PAGE_TOO_BIG_MESSAGE: Final = (
    "Page {ordinal} of this PDF is too large to convert to an image. Resize the page and "
    "upload it again."
)
TIMED_OUT_MESSAGE: Final = (
    "This PDF took too long to process and was stopped. It may be unusually complex; "
    "simplify it or split it and upload it again."
)

# PyMuPDF signals a bad document with its own `FzError*` family and, depending on how far
# into the file the fault is, with plain `RuntimeError` (`FileDataError` is one) or
# `ValueError`. Named explicitly rather than caught as `Exception`: a blanket catch here
# would also swallow an `AssertionError` raised by a test probe inside the render seam,
# turning a red probe green -- which is the defect class this task is reviewed against.
_LIBRARY_ERRORS: Final = (pymupdf.mupdf.FzErrorBase, RuntimeError, ValueError)


# Suffix-free to match `IllegalTransition` and `StageFailed`: the exceptions this
# project raises read as a pair at every call site.
class UnprocessablePdf(Exception):  # noqa: N818
    """The upload cannot be rasterized, and the reason is the user's to act on.

    Deliberately an `Exception` and not a `BaseException`: `StageRunner.run` catches
    `Exception`, which is what turns this into a `FAILED` guide carrying a readable
    `last_error` instead of a dead worker (AC3).

    `str(exc)` is written for a reviewer. The library's own diagnosis is preserved as the
    `__cause__`, so nothing is lost locally while nothing leaks into the column that
    reaches an API response.
    """

    #: `stepkit_core.errors.UserFacing`. This is what makes the sentence above true
    #: rather than aspirational: `summarise_failure` stops its chain walk here, so the
    #: parser's type, its internal codes and its version-specific frame numbers stay in
    #: `__cause__` and out of `Guide.last_error`. Structural, so `pipeline/` needs no
    #: import of `adapters/` to honour it (D-015 layering).
    user_facing: bool = True


@dataclass(frozen=True)
class _RenderedPage:
    """One page's PNG and the pixel size of the raster the crops will be measured against."""

    data: bytes
    width_px: int
    height_px: int


def _render_page(document: pymupdf.Document, index: int, dpi: int) -> _RenderedPage:
    """Render one page. The seam the streaming probes observe -- see the module docstring.

    `pixmap.width`/`height` rather than `page.rect`: the rect is in points, so reading the
    size from it records 612x792 for a Letter page whatever the DPI, and every normalized
    `BBox` converted back to a pixel crop would then be wrong by the DPI ratio.

    The rect *is* read first, for one thing only: to refuse a page whose raster would be
    larger than `MAX_PIXELS`. That has to happen before `get_pixmap`, because the whole
    cost being bounded is the allocation `get_pixmap` performs -- a check on
    `pixmap.width * pixmap.height` would refuse the page having already paid the 833 MB.
    """
    page = document.load_page(index)
    # Points to pixels at this DPI, which is what MuPDF is about to allocate samples for.
    width = page.rect.width * dpi / 72
    height = page.rect.height * dpi / 72
    if width * height > MAX_PIXELS:
        raise UnprocessablePdf(PAGE_TOO_BIG_MESSAGE.format(ordinal=index + 1))
    pixmap = page.get_pixmap(dpi=dpi)
    return _RenderedPage(pixmap.tobytes("png"), pixmap.width, pixmap.height)


class PdfIngestor:
    """Satisfies `ports.Ingestor` structurally, never by subclassing (D-008)."""

    def __init__(
        self,
        blobs: BlobStore,
        *,
        dpi: int = RASTER_DPI,
        timeout_s: float = INGEST_TIMEOUT_SECONDS,
    ) -> None:
        self._blobs = blobs
        self._dpi = dpi
        # A keyword for the same reason `dpi` is one (D-020.5): no setting reads it, and
        # it exists so a test can present a real document against a short deadline rather
        # than spending two minutes proving the deadline is there.
        self._timeout_s = timeout_s

    async def ingest(self, guide_id: uuid.UUID, source: BlobRef) -> Sequence[Page]:
        """Rasterize `source` into the blob store and return one `Page` per page.

        Returns rows and writes none of them: under D-007 the runner owns the transaction
        that replaces this stage's prior output, and an adapter that wrote its own rows
        could not take part in it.

        Raises `UnprocessablePdf` for anything the file itself makes impossible, and for
        anything it makes too expensive (SEC1).
        """
        try:
            async with asyncio.timeout(self._timeout_s):
                return await self._ingest(guide_id, source)
        except TimeoutError as exc:
            # The backstop over the three size bounds, which can each be satisfied by a
            # document that is still minutes of work. A render already handed to
            # `to_thread` finishes in its thread -- MuPDF cannot be interrupted mid-page
            # -- but the loop stops, so the cost is bounded by one page rather than by
            # the document.
            raise UnprocessablePdf(TIMED_OUT_MESSAGE) from exc

    async def _ingest(self, guide_id: uuid.UUID, source: BlobRef) -> Sequence[Page]:
        data = await self._blobs.get(source)
        # Checked here, before the parser sees a byte. `data` is referenced by `document`
        # until `close()`, so the whole upload is resident for the entire ingest: this is
        # the term the module docstring's "peak memory is one raster" does not cover, and
        # this bound is what makes that understatement acceptable.
        if len(data) > MAX_PDF_BYTES:
            raise UnprocessablePdf(TOO_LARGE_MESSAGE)
        document = await asyncio.to_thread(self._open, data)
        try:
            # Every check runs before a single page is stored, so a refused upload leaves
            # nothing behind (`test_a_pdf_refused_before_any_rendering_stores_nothing`).
            #
            # `needs_pass` and `page_count` go through the same translation seam `_open`
            # uses. Both read the document's structure, and a file that opens cleanly can
            # still have a page tree that disagrees with its own `/Count` -- which makes
            # `page_count` raise `RuntimeError` from deep inside the library. Outside this
            # try/except that escaped `ingest` entirely and AC3 was false for every
            # structurally-broken-but-openable document (docs/BUGLOG.md B-013).
            try:
                encrypted = bool(document.needs_pass)
                # Read once into a local: it was read twice, and a property that can raise
                # is also a property that can disagree with itself between two reads.
                page_count = int(document.page_count)
            except _LIBRARY_ERRORS as exc:
                raise UnprocessablePdf(CORRUPT_MESSAGE) from exc

            if encrypted:
                raise UnprocessablePdf(ENCRYPTED_MESSAGE)
            if page_count == 0:
                raise UnprocessablePdf(EMPTY_MESSAGE)
            if page_count > MAX_PAGES:
                raise UnprocessablePdf(TOO_MANY_PAGES_MESSAGE)

            pages: list[Page] = []
            for index in range(page_count):
                rendered = await self._render(document, index)
                ref = await self._blobs.put(rendered.data, PAGE_CONTENT_TYPE)
                pages.append(
                    Page(
                        guide_id=guide_id,
                        # 1-based, matching how a reader numbers pages (`domain/page.py`).
                        ordinal=index + 1,
                        width_px=rendered.width_px,
                        height_px=rendered.height_px,
                        image_blob_key=ref.key,
                    )
                )
                # Releases the raster before the next one is rendered, which is the whole
                # of AC4: peak memory is one page, not the document. Without it the loop
                # variable holds page N while page N+1 is being rendered.
                del rendered
            return tuple(pages)
        finally:
            document.close()

    @staticmethod
    def _open(data: bytes) -> pymupdf.Document:
        try:
            return pymupdf.open(stream=data, filetype="pdf")
        except _LIBRARY_ERRORS as exc:
            raise UnprocessablePdf(CORRUPT_MESSAGE) from exc

    async def _render(self, document: pymupdf.Document, index: int) -> _RenderedPage:
        """Render in a worker thread: MuPDF is CPU-bound C and the worker is one loop."""
        try:
            return await asyncio.to_thread(_render_page, document, index, self._dpi)
        except _LIBRARY_ERRORS as exc:
            # Per page, because a manual with one damaged page is still diagnosable --
            # the reviewer is told which page to look at -- and because failing the whole
            # stage is the only safe outcome either way (D-007 replaces all or nothing).
            raise UnprocessablePdf(RENDER_FAILED_MESSAGE.format(ordinal=index + 1)) from exc


def rasterize_stage(ingestor: Ingestor) -> StageFn:
    """Adapt an `Ingestor` to the stage signature the runner calls (D-018).

    RASTERIZED creates rows in a table it owns and patches nothing, so `patches` stays
    empty and the shape alone says what kind of stage this is -- no caller branches on
    `GuideStatus` to write it correctly.

    The repository argument is accepted and unused: this stage reads nothing that earlier
    stages wrote, and it must not write, because the runner is the only committer
    (D-017). It lives here beside the adapter rather than in `pipeline/`, which stays free
    of concrete implementations; P0-11's worker is the composition root that pairs this
    with a `GuideStatus` key.
    """

    async def rasterize(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        source = BlobRef(key=guide.source_blob_key, content_type=SOURCE_CONTENT_TYPE)
        return StageOutput(rows=await ingestor.ingest(guide.id, source))

    return rasterize
