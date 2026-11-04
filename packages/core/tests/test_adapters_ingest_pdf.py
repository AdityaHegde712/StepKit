"""`PdfIngestor`: rasterize every page at 200 DPI into the blob store (P0-07).

**No PDF is committed (AC5, D-010).** Every fixture here is authored in-process by
PyMuPDF or assembled byte by byte, so nothing copyrighted can reach the repository even
by accident, and `test_no_pdf_is_tracked_in_the_repository` keeps that true for the
repository as a whole rather than for this file.

Each test names the change that turns it red. A probe nobody has run is not evidence
(B-009), and a probe drawn from the implementation's own design tests the design's
intent rather than its coverage (B-007) -- so the malformed-input cases are derived from
the *claim* in AC3 ("encrypted, corrupt, or zero-page"), not from the branches the
ingestor happens to have.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import uuid
import weakref
from collections.abc import Callable, Iterator, Sequence
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, cast

import pymupdf
import pytest

from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.adapters.ingest import PdfIngestor, UnprocessablePdf
from stepkit_core.adapters.ingest import pdf as pdf_module
from stepkit_core.adapters.ingest.pdf import SOURCE_CONTENT_TYPE, rasterize_stage
from stepkit_core.domain import Guide, Page
from stepkit_core.pipeline.runner import summarise_failure
from stepkit_core.ports import BlobRef, BlobStore, Ingestor
from stepkit_core.store.repositories import StageOutput, StageOutputRepository

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]

PNG = "image/png"
LETTER = (612.0, 792.0)
A4_LANDSCAPE = (842.0, 595.0)
# 200 DPI over 72 pt/inch. Spelled out so the expectation is independent of the constant
# the implementation uses -- importing RASTER_DPI here would make the test agree with
# whatever DPI the adapter happened to choose.
LETTER_AT_200_DPI = (1700, 2200)
A4_LANDSCAPE_AT_200_DPI = (2339, 1653)


def build_pdf(pages: Sequence[tuple[tuple[float, float], str]]) -> bytes:
    """A self-authored PDF: one page per entry, drawn from its label (AC5)."""
    document = pymupdf.open()
    for (width, height), label in pages:
        page = document.new_page(width=width, height=height)
        page.insert_text((72, 144), label, fontsize=24)
        page.draw_rect(pymupdf.Rect(60, 60, width - 60, height - 60))
    data: bytes = document.tobytes()
    document.close()
    return data


def build_encrypted_pdf() -> bytes:
    """AES-256 with a user password, which is what an upload of a locked manual is."""
    document = pymupdf.open()
    document.new_page(width=LETTER[0], height=LETTER[1])
    data: bytes = document.tobytes(
        encryption=pymupdf.mupdf.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="user"
    )
    document.close()
    return data


def build_zero_page_pdf() -> bytes:
    """A structurally valid PDF whose page tree is empty.

    Hand-assembled because PyMuPDF refuses to *write* one ("cannot save with zero pages")
    while reading one perfectly happily -- which is the whole hazard: the file arrives
    from somewhere else, opens without error, and yields nothing to rasterize.
    """
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [] /Count 0 >>"]
    out = bytearray(b"%PDF-1.7\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    start_xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%EOF\n" % (
        len(objects) + 1,
        start_xref,
    )
    return bytes(out)


def build_bad_page_count_pdf() -> bytes:
    """A PDF that opens cleanly and then lies about how many pages it has.

    The page tree is empty but declares `/Count 9999999`, so `pymupdf.open` succeeds and
    `document.page_count` raises `RuntimeError: code=7: Invalid number of pages`. That is
    a fourth AC3 shape none of the three fixtures above reaches: the file is neither
    encrypted, nor unreadable, nor honestly empty. ~240 bytes, authored here, so D-010 and
    AC5 are untouched.
    """
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [] /Count 9999999 >>",
    ]
    out = bytearray(b"%PDF-1.7\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    start_xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%EOF\n" % (
        len(objects) + 1,
        start_xref,
    )
    return bytes(out)


def build_corrupt_pdf() -> bytes:
    """Bytes that are not an object graph.

    Not a truncated PDF: PyMuPDF repairs one of those and rasterizes it, so a truncation
    fixture would be testing the repair path while claiming to test corruption.
    """
    return b"%PDF-1.7\n" + b"\x00\xffnot an object graph" * 32


class TracingBlobStore:
    """A `BlobStore` that records when it was called, wrapping a real one.

    It is one half of the streaming probe: on its own, a put counter cannot tell
    "render one, store one" from "render forty, store forty".
    """

    def __init__(self, inner: BlobStore, timeline: list[str]) -> None:
        self._inner = inner
        self.timeline = timeline

    async def put(self, data: bytes, content_type: str) -> BlobRef:
        ref = await self._inner.put(data, content_type)
        self.timeline.append(f"put {ref.key[:8]}")
        return ref

    async def get(self, ref: BlobRef) -> bytes:
        return await self._inner.get(ref)

    def url(self, ref: BlobRef) -> str:
        return self._inner.url(ref)


class ForbiddenRepository:
    """Any attribute access is a stage writing to the database, which D-018 forbids."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(
            f"the RASTERIZED stage called StageOutputRepository.{name}; a stage returns a "
            "StageOutput and the runner is the only committer (D-017, D-018)"
        )


@pytest.fixture
def timeline(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Records every render, in order, and holds a weak reference to each page raster.

    Patches the module-level `_render_page` -- the seam the streaming contract is written
    at -- so the sequence is observed rather than inferred from a memory number, which is
    the AC4 measurement that passes whatever the implementation does.
    """
    events: list[str] = []
    real = pdf_module._render_page
    live: list[weakref.ReferenceType[object]] = []

    def traced(document: pymupdf.Document, index: int, dpi: int) -> Any:
        stale = [ref for ref in live if ref() is not None]
        assert not stale, (
            f"{len(stale)} earlier page raster(s) were still in memory when page "
            f"{index + 1} began rendering; pages are not streamed"
        )
        rendered = real(document, index, dpi)
        live.append(weakref.ref(rendered))
        events.append(f"render {index + 1}")
        return rendered

    monkeypatch.setattr(pdf_module, "_render_page", traced)
    yield events


async def store_source(store: LocalBlobStore, data: bytes) -> BlobRef:
    return await store.put(data, SOURCE_CONTENT_TYPE)


def guide_for(source_key: str) -> Guide:
    return Guide(source_filename="manual.pdf", source_blob_key=source_key, public_slug="abcd1234")


def blob_files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


# --------------------------------------------------------------------------- AC1


async def test_pdf_ingestor_satisfies_the_ingestor_port(tmp_path: Path) -> None:
    """Structural, never by subclassing (D-008). Red if `ingest` is renamed or made sync."""
    assert isinstance(PdfIngestor(LocalBlobStore(tmp_path)), Ingestor)


async def test_a_three_page_pdf_yields_three_pages_rasterized_at_200_dpi(tmp_path: Path) -> None:
    """AC1. Ordinals are 1-based and in reading order; pixel sizes are the raster's.

    Red if the DPI is anything but 200 -- the naive pass recorded the PDF's point size, so
    a letter page came out 612x792 instead of 1700x2200 -- if ordinals are 0-based or
    shifted, or if the dimensions stop being read per page: the middle page is a different
    size and a different orientation precisely so that one size copied across all three
    cannot pass.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(
        store, build_pdf([(LETTER, "Alpha"), (A4_LANDSCAPE, "Beta"), (LETTER, "Gamma")])
    )
    guide_id = uuid.uuid4()

    pages = await PdfIngestor(store).ingest(guide_id, source)

    assert [page.ordinal for page in pages] == [1, 2, 3]
    assert [(page.width_px, page.height_px) for page in pages] == [
        LETTER_AT_200_DPI,
        A4_LANDSCAPE_AT_200_DPI,
        LETTER_AT_200_DPI,
    ]
    assert {page.guide_id for page in pages} == {guide_id}


async def test_each_page_row_points_at_the_bytes_of_that_page_and_no_other(
    tmp_path: Path,
) -> None:
    """Binds `ordinal` to the raster it actually names (AC1 and AC2 together).

    The ordinal list above is satisfied by any permutation of the images, so this test
    re-renders each page independently and asserts the stored key is the digest of *that*
    page. Red if the pages are stored in a different order than they are numbered.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    pdf = build_pdf([(LETTER, "Alpha"), (A4_LANDSCAPE, "Beta"), (LETTER, "Gamma")])
    source = await store_source(store, pdf)

    pages = await PdfIngestor(store).ingest(uuid.uuid4(), source)

    document = pymupdf.open(stream=pdf, filetype="pdf")
    expected = [
        hashlib.sha256(document.load_page(index).get_pixmap(dpi=200).tobytes("png")).hexdigest()
        for index in range(3)
    ]
    document.close()
    assert [page.image_blob_key for page in pages] == expected


# --------------------------------------------------------------------------- AC2


async def test_two_identical_pages_dedupe_to_one_blob(tmp_path: Path) -> None:
    """AC2. Pages 1 and 3 carry the same drawing and the same text, so they are the same
    bytes; page 2 is a different size with different content.

    Not blank pages: a generator emitting identical *empty* pages would make this green
    through an accident of the fixture rather than through content addressing.

    Red if `put` stops digesting the bytes -- a uuid key gives three blobs and three
    distinct keys. Its negative control is the test below; together they separate
    "dedupes identical pages" from "returns one key for everything".
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(
        store, build_pdf([(LETTER, "Alpha"), (A4_LANDSCAPE, "Beta"), (LETTER, "Alpha")])
    )

    pages = await PdfIngestor(store).ingest(uuid.uuid4(), source)
    keys = [page.image_blob_key for page in pages]

    assert keys[0] == keys[2], "two identical pages were stored as two blobs"
    assert keys[0] != keys[1]
    assert len(blob_files(tmp_path / "blobs")) == 3, "expected the source plus two page blobs"


async def test_pages_that_differ_are_never_collapsed_into_one_blob(tmp_path: Path) -> None:
    """The probe that proves the dedupe test can tell dedupe from no-dedupe.

    A `put` returning a constant key passes the test above and quietly renders every page
    of every manual as the same image. Red for exactly that, and red for a digest taken
    over something other than the bytes (the page index, the ordinal, the guide id).
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(
        store, build_pdf([(LETTER, "Alpha"), (A4_LANDSCAPE, "Beta"), (LETTER, "Gamma")])
    )

    pages = await PdfIngestor(store).ingest(uuid.uuid4(), source)
    keys = [page.image_blob_key for page in pages]

    assert len(set(keys)) == 3, keys
    stored = {path.name for path in blob_files(tmp_path / "blobs")}
    assert set(keys) <= stored
    assert len(stored) == 4, "expected the source plus three distinct page blobs"


async def test_re_running_the_ingest_writes_no_second_copy_of_anything(tmp_path: Path) -> None:
    """D-007: a re-run reproduces the first run's rows byte for byte, and its blobs too.

    Red if the key carries anything per-run -- a timestamp, a uuid, the `Page.id` -- which
    would make every retry double the blob store and break the content-addressing
    property that makes a retry free.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(
        store, build_pdf([(LETTER, "Alpha"), (A4_LANDSCAPE, "Beta"), (LETTER, "Alpha")])
    )
    ingestor = PdfIngestor(store)
    guide_id = uuid.uuid4()

    first = await ingestor.ingest(guide_id, source)
    after_first = blob_files(tmp_path / "blobs")
    second = await ingestor.ingest(guide_id, source)

    assert [page.image_blob_key for page in first] == [page.image_blob_key for page in second]
    assert blob_files(tmp_path / "blobs") == after_first


# --------------------------------------------------------------------------- AC3

MALFORMED: dict[str, Callable[[], bytes]] = {
    "bad_page_count": build_bad_page_count_pdf,
    "corrupt": build_corrupt_pdf,
    "encrypted": build_encrypted_pdf,
    "zero_page": build_zero_page_pdf,
}


@pytest.mark.parametrize("kind", sorted(MALFORMED))
async def test_a_pdf_that_cannot_be_rasterized_raises_unprocessable_pdf(
    tmp_path: Path, kind: str
) -> None:
    """AC3, all three inputs, each its own case so a green run names which one it covers.

    Red if any of the three is left to the library: an encrypted file rasterizes zero
    pages in silence, a zero-page file returns an empty sequence that reads as success
    three stages later, and a corrupt one raises `pymupdf.FileDataError` -- a library type
    no caller above has any reason to know about.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(store, MALFORMED[kind]())

    with pytest.raises(UnprocessablePdf):
        await PdfIngestor(store).ingest(uuid.uuid4(), source)


@pytest.mark.parametrize("kind", sorted(MALFORMED))
async def test_the_failure_message_is_fit_for_a_reviewer_to_read(tmp_path: Path, kind: str) -> None:
    """AC3's "user-facing" half, checked against what actually reaches `Guide.last_error`.

    `summarise_failure` (D-017.4) is the sanitiser on that path, so the probe runs the
    exception through it and asserts the redaction never had to fire: a `[redacted]` in
    the output means a path or a DSN *was* in the message, not that the message was safe.
    It also assigns the summary to a real `Guide`, which is how D-014.3's 2000-character
    cap is proven rather than measured.

    **The leak loop and the path regex run over `summary`, not only over `message`.**
    `message` is the module constant the adapter itself raised, so it cannot contain a
    leak by construction and asserting over it alone proves nothing about the string that
    is persisted. `summary` is the object this docstring makes its claim about: it is what
    `Guide.last_error` holds and what an API response renders, and before SEC3 it carried
    the chained `FzError*` type and `at mupdf.py:53204` straight out of the engine -- a
    version-fingerprinting primitive handed to an unauthenticated uploader. The `message`
    assertions are kept as well; this test adds, it does not substitute.

    Red if the message carries a filesystem path, a library name, a pointer repr, or
    nothing actionable at all -- and red if any of those reach the summary instead.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(store, MALFORMED[kind]())

    with pytest.raises(UnprocessablePdf) as caught:
        await PdfIngestor(store).ingest(uuid.uuid4(), source)

    message = str(caught.value)
    assert message.strip(), "an empty message is not a user-facing one"
    assert message[0].isupper() and message.endswith("."), message
    for leak in ("mupdf", "fitz", "pymupdf", "traceback", "0x", "://"):
        assert leak not in message.lower(), f"{leak!r} leaked into a user-facing message: {message}"
    assert not re.search(r"[A-Za-z]:[\\/]|(?<![\w.~])/[\w.\-]+/", message), message

    summary = summarise_failure(caught.value)
    assert message in summary
    assert "[redacted]" not in summary, f"the sanitiser had to redact something: {summary}"
    for leak in ("mupdf", "fitz", "pymupdf", "traceback", "0x", "://"):
        assert leak not in summary.lower(), f"{leak!r} leaked into Guide.last_error: {summary}"
    assert not re.search(r"[A-Za-z]:[\\/]|(?<![\w.~])/[\w.\-]+/", summary), summary
    Guide(
        source_filename="manual.pdf",
        source_blob_key="0" * 64,
        public_slug="abcd1234",
        last_error=summary,
    )


async def test_unprocessable_pdf_is_catchable_by_the_runners_failure_path(tmp_path: Path) -> None:
    """The worker survives it (AC3), stated as the property the runner relies on.

    `StageRunner.run` catches `Exception`. A `BaseException` subclass would walk straight
    out of the stage, past the FAILED write, and kill the worker loop. Red if the base
    class changes.
    """
    assert issubclass(UnprocessablePdf, Exception)

    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(store, build_corrupt_pdf())
    try:
        await PdfIngestor(store).ingest(uuid.uuid4(), source)
    except Exception as exc:  # the point of the test is that `Exception` is enough
        assert isinstance(exc, UnprocessablePdf)
    else:
        pytest.fail("a corrupt PDF was ingested without error")


async def test_a_pdf_refused_before_any_rendering_stores_nothing(tmp_path: Path) -> None:
    """The encrypted and zero-page checks run before the loop, not inside it.

    Named for what it actually proves. A test called "a failed ingest stores no page
    blobs" would be green here and false in general -- see the test below -- which is the
    shape this project keeps hitting (B-010): a name that claims more than the assertion.

    Red if either pre-flight check moves after the render loop.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(store, build_encrypted_pdf())
    before = blob_files(tmp_path / "blobs")

    with pytest.raises(UnprocessablePdf):
        await PdfIngestor(store).ingest(uuid.uuid4(), source)

    assert blob_files(tmp_path / "blobs") == before


async def test_a_page_that_will_not_render_fails_the_stage_and_names_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fault found partway through is a failed stage, not a short guide.

    Stated here rather than left implicit, because the alternative a developer reaches
    for -- skip the page and carry on -- produces a manual that is silently missing a
    step, which is the worst available outcome for an assembly instruction.

    The blobs written before the fault are deliberately *not* cleaned up: a blob write is
    not transactional with the database (`ports/blobstore.py`), the runner's transaction
    rolls back so no `Page` row references them, and deleting on failure is the unsafe
    option because another guide may already reference the identical content. The
    assertion records that, so a future "fix" that deletes them has to argue with a test.

    Red if a render failure is swallowed per page, or if the message stops naming which
    page failed.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(
        store, build_pdf([(SMALL, "one"), (SMALL, "two"), (SMALL, "three")])
    )
    real = pdf_module._render_page

    def fail_on_the_third(document: pymupdf.Document, index: int, dpi: int) -> Any:
        if index == 2:
            raise pymupdf.mupdf.FzErrorFormat("code=7: no objects found")
        return real(document, index, dpi)

    monkeypatch.setattr(pdf_module, "_render_page", fail_on_the_third)

    with pytest.raises(UnprocessablePdf) as caught:
        await PdfIngestor(store).ingest(uuid.uuid4(), source)

    assert "Page 3" in str(caught.value), str(caught.value)
    assert len(blob_files(tmp_path / "blobs")) == 3, "expected the source plus two orphan rasters"


# --------------------------------------------------------------------------- AC4

STREAMED_PAGES = 40
SMALL = (200.0, 200.0)


async def test_forty_pages_are_rendered_and_stored_one_at_a_time(
    tmp_path: Path, timeline: list[str]
) -> None:
    """AC4, as the streaming property rather than as a memory number.

    A peak-RSS assertion over a small fixture passes whatever the implementation does;
    this one cannot. The timeline must alternate render, put, render, put ... for all 40
    pages. Red the moment the implementation builds a list of rendered pages and stores
    them afterwards -- the naive pass did exactly that, and the timeline came back as 40
    renders followed by 40 puts.
    """
    inner = LocalBlobStore(tmp_path / "blobs")
    pdf = build_pdf([(SMALL, f"page {number}") for number in range(1, STREAMED_PAGES + 1)])
    source = await store_source(inner, pdf)
    traced = TracingBlobStore(inner, timeline)
    timeline.clear()

    pages = await PdfIngestor(traced).ingest(uuid.uuid4(), source)

    assert len(pages) == STREAMED_PAGES
    assert [event.split()[0] for event in timeline] == ["render", "put"] * STREAMED_PAGES, timeline


async def test_no_page_raster_survives_into_the_next_page(
    tmp_path: Path, timeline: list[str]
) -> None:
    """The other half of AC4: at most one rendered page is alive at any moment.

    Alternating calls alone would still permit keeping every raster in a list for a later
    pass. The `timeline` fixture holds a weak reference to each rendered page and asserts,
    before rendering the next one, that every earlier one has been collected -- so a
    single accumulating list anywhere in `ingest` turns this red with a count of what was
    still resident.
    """
    inner = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(
        inner, build_pdf([(SMALL, f"page {number}") for number in range(1, STREAMED_PAGES + 1)])
    )

    pages = await PdfIngestor(inner).ingest(uuid.uuid4(), source)

    assert len(pages) == STREAMED_PAGES
    assert len([event for event in timeline if event.startswith("render")]) == STREAMED_PAGES


# --------------------------------------------------------------------------- AC5


def test_no_pdf_is_tracked_in_the_repository() -> None:
    """D-010, as a guard over the whole repository rather than over this file.

    Every fixture above is authored in-process, so the rule this protects is the one a
    future task breaks by reflex: dropping a real manual into `tests/fixtures/` to debug
    something. Red the moment any `.pdf` is tracked by git.
    """
    tracked = subprocess.run(
        ["git", "ls-files", "--", "*.pdf", "*.PDF"],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()

    assert tracked == [], f"copyrighted source material may not be committed (D-010): {tracked}"


def test_the_corpus_directory_is_ignored_in_full() -> None:
    """`data/` holds fetched manuals, rendered pages and cache; none may be committed.

    Checked through `git check-ignore` rather than by reading `.gitignore`, because the
    question is what git does, not what the file appears to say. Red if a future edit
    narrows the rule back to individual subdirectories.
    """
    probe = subprocess.run(
        ["git", "check-ignore", "-q", "data/anything-at-all.png"],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert probe.returncode == 0, "data/ is not gitignored in full (D-010)"


# --------------------------------------------------------------------------- D-018


async def test_the_rasterize_stage_returns_page_rows_and_no_patches(tmp_path: Path) -> None:
    """D-018: RASTERIZED creates rows in a table it owns and patches nothing.

    Red if the stage returns a bare sequence again (C1's shape), if it patches rows an
    earlier stage made, if it writes to the database itself -- the repository it is handed
    raises on any attribute access -- or if `StageOutput` stops being frozen.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(store, build_pdf([(LETTER, "Alpha"), (LETTER, "Beta")]))
    guide = guide_for(source.key)

    stage = rasterize_stage(PdfIngestor(store))
    output = await stage(guide, cast(StageOutputRepository, ForbiddenRepository()))

    assert isinstance(output, StageOutput)
    assert tuple(output.patches) == ()
    assert [type(row) for row in output.rows] == [Page, Page]
    assert [cast(Page, row).guide_id for row in output.rows] == [guide.id, guide.id]
    with pytest.raises(FrozenInstanceError):
        output.rows = ()  # type: ignore[misc]


# ------------------------------------------------------- SEC1: attacker-controlled bounds
#
# Every test below builds the hostile input for real -- a genuine oversized MediaBox, a
# genuine page count over the limit, genuinely oversized bytes. Lowering a constant to 1
# and feeding it a normal page would prove only that the comparison executes; it would
# not prove the bomb is refused. The one exception is the wall clock, where the hostile
# document is real and only the deadline is shortened, because the honest version of that
# test would take two minutes.

MAX_PDF_BYTES_EXPECTED = 64 * 1024 * 1024
MAX_PAGES_EXPECTED = 500
MAX_PIXELS_EXPECTED = 40_000_000
INGEST_TIMEOUT_EXPECTED = 120.0

# 6000 pt square. At 200 DPI that is 16667x16667 px = 277.8 Mpx, which MuPDF would
# materialise as ~833 MB of pixmap samples from a 520-byte file.
BOMB_PAGE = (6000.0, 6000.0)


def test_the_bounds_are_the_values_the_audit_fixed() -> None:
    """The four constants, spelled out here rather than imported into every assertion.

    Red if a bound is quietly widened. Stating the numbers once, in one test, is what
    lets the probes below read as "a real bomb is refused" instead of agreeing with
    whatever the adapter currently happens to hold (the LETTER_AT_200_DPI precedent).
    """
    assert pdf_module.MAX_PDF_BYTES == MAX_PDF_BYTES_EXPECTED
    assert pdf_module.MAX_PAGES == MAX_PAGES_EXPECTED
    assert pdf_module.MAX_PIXELS == MAX_PIXELS_EXPECTED
    assert pdf_module.INGEST_TIMEOUT_SECONDS == INGEST_TIMEOUT_EXPECTED


def test_a_letter_page_at_the_stored_dpi_sits_well_inside_the_pixel_bound() -> None:
    """The bound is generous, asserted rather than claimed (B-011's rule).

    `MAX_PIXELS` is a defence over a computed value, so the largest value the normal path
    can produce is written down beside it: a Letter page at 200 DPI is 3.74 Mpx, an order
    of magnitude under the limit. Red if RASTER_DPI is raised to the point that ordinary
    manuals start being refused -- which is the failure mode of a bound set by feel.
    """
    width, height = LETTER_AT_200_DPI

    assert width * height * 10 < pdf_module.MAX_PIXELS, (width, height)


async def test_a_pdf_larger_than_the_limit_is_refused_before_it_is_parsed(
    tmp_path: Path,
) -> None:
    """SEC1.1. The source bytes stay resident for the whole ingest, so they are bounded.

    `data = await self._blobs.get(source)` holds the entire upload in memory until
    `ingest` returns, which is the part of "peak memory is one raster" the AC4 docstring
    understated. The fixture is a *valid* PDF padded past the limit, so a pass here cannot
    be an accident of the parser refusing it for some other reason.

    Red if the size check is removed, moved after `_open`, or widened: without it a single
    request pins an unbounded number of megabytes for the duration of the stage.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    base = build_pdf([(SMALL, "oversized")])
    padding = b"\n%" + b"p" * (MAX_PDF_BYTES_EXPECTED + 1 - len(base) - 2)
    oversized = base + padding
    assert len(oversized) == MAX_PDF_BYTES_EXPECTED + 1
    source = await store_source(store, oversized)
    before = blob_files(tmp_path / "blobs")

    with pytest.raises(UnprocessablePdf) as caught:
        await PdfIngestor(store).ingest(uuid.uuid4(), source)

    assert "large" in str(caught.value).lower(), str(caught.value)
    assert blob_files(tmp_path / "blobs") == before, "an oversized upload was partly rasterized"


async def test_a_pdf_with_more_pages_than_the_limit_is_refused(tmp_path: Path) -> None:
    """SEC1.2. A real 501-page document, not a patched constant.

    The audit's measured bomb is 2000 pages of oversized MediaBox in 208 KB -- roughly a
    quarter hour of pegged CPU per worker, repeated by the next worker once the first
    loses its visibility-timeout claim. Page count is the multiplier, so it is bounded on
    its own rather than left to the wall clock.

    Red if the page bound is removed: this document would then render 501 rasters.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(store, build_pdf([((72.0, 72.0), "p")] * (MAX_PAGES_EXPECTED + 1)))
    before = blob_files(tmp_path / "blobs")

    with pytest.raises(UnprocessablePdf) as caught:
        await PdfIngestor(store).ingest(uuid.uuid4(), source)

    assert "pages" in str(caught.value).lower(), str(caught.value)
    assert blob_files(tmp_path / "blobs") == before, "a page-bomb was partly rasterized"


async def test_a_page_whose_raster_would_exceed_the_pixel_bound_is_refused(
    tmp_path: Path,
) -> None:
    """SEC1.3. The measured 520-byte bomb: `/MediaBox [0 0 6000 6000]`.

    At 200 DPI this one page is 277.8 Mpx, which MuPDF materialises as about 833 MB of
    samples before anything else in the process gets a say. The worker OOMs, drops its
    claim (`ports/queue.py:105`), and the next worker renders the same bomb.

    Red if the pixel bound is removed. **MuPDF's own `FzErrorLimit` is not a substitute**
    and does not make this green: it fires above the 833 MB point, which is past the
    memory this worker has.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(store, build_pdf([(BOMB_PAGE, "boom")]))

    with pytest.raises(UnprocessablePdf) as caught:
        await PdfIngestor(store).ingest(uuid.uuid4(), source)

    assert "Page 1" in str(caught.value), str(caught.value)


async def test_the_pixel_bound_is_checked_before_the_pixmap_is_allocated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound only helps if it runs *before* the allocation it is bounding.

    A check placed after `get_pixmap` would refuse the page having already paid the
    833 MB, which is the whole cost. `get_pixmap` is replaced with one that raises
    `AssertionError` -- a type the adapter does not catch -- so if it is ever reached the
    test fails with that message rather than with `UnprocessablePdf`.

    Red if the dimensions are read from the pixmap instead of computed from `page.rect`.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(store, build_pdf([(BOMB_PAGE, "boom")]))

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("get_pixmap was called for a page over MAX_PIXELS")

    monkeypatch.setattr(pymupdf.Page, "get_pixmap", forbidden)

    with pytest.raises(UnprocessablePdf):
        await PdfIngestor(store).ingest(uuid.uuid4(), source)


async def test_an_ingest_that_outruns_its_deadline_is_refused(tmp_path: Path) -> None:
    """SEC1.4. A wall clock over the whole ingest, because the other three can be combined.

    Page count, page size and input size each bound one dimension; a document that sits
    just under all three on every one of 500 pages still costs minutes. The deadline is
    the backstop, and it is a constructor keyword for the same reason `dpi` is (D-020.5):
    the document here is genuinely 120 pages, only the deadline is shortened, because the
    honest version of this test would take two minutes.

    Red if `asyncio.timeout` is removed: the loop would then run all 120 pages.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(
        store, build_pdf([(SMALL, f"page {number}") for number in range(1, 121)])
    )

    with pytest.raises(UnprocessablePdf) as caught:
        await PdfIngestor(store, timeout_s=0.01).ingest(uuid.uuid4(), source)

    assert "too long" in str(caught.value).lower(), str(caught.value)


# ------------------------------------------------------- SEC3: the user-facing marker


async def test_a_user_facing_failure_does_not_publish_the_engines_identity(
    tmp_path: Path,
) -> None:
    """SEC3, stated directly rather than only as a leak-loop miss.

    `summarise_failure` walks `__cause__` and prints frames, so before the marker existed
    `Guide.last_error` carried `caused by FzErrorFormat: code=7: no objects found` and
    `at mupdf.py:53204` -- the parser's identity and a version-specific line number,
    handed to whoever uploaded the file. That is a fingerprinting primitive for choosing a
    CVE, and `pdf.py`'s own docstring claimed the opposite.

    `raise ... from exc` still sets `__cause__`, so a local log handler loses nothing;
    only the persisted summary stops at the exception the adapter raised.

    Red if the marker is dropped, ignored by the runner, or set to False.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    source = await store_source(store, build_corrupt_pdf())

    with pytest.raises(UnprocessablePdf) as caught:
        await PdfIngestor(store).ingest(uuid.uuid4(), source)

    assert caught.value.__cause__ is not None, "the cause must survive for a log handler"
    summary = summarise_failure(caught.value)

    assert "caused by" not in summary, summary
    assert "FzError" not in summary, summary


def test_summarise_failure_still_walks_the_chain_for_everything_else() -> None:
    """The negative control for the test above (B-010's one-probe-per-claim rule).

    A `summarise_failure` that simply stopped walking chains would pass every assertion
    above while silently destroying D-017.4's "carries the chained cause", which is how
    every *internal* stage failure is diagnosed. Red for exactly that.
    """
    try:
        try:
            raise ValueError("the real reason")
        except ValueError as inner:
            raise RuntimeError("the stage gave up") from inner
    except RuntimeError as outer:
        summary = summarise_failure(outer)

    assert "caused by ValueError: the real reason" in summary, summary
