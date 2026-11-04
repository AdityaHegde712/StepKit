"""`PassthroughLayoutAnalyzer`: one full-page diagram region per page (P0-08).

The adapter is a deliberate Phase 0 stand-in, so most of what is worth asserting is
*not* "it computed the right box" -- it computes a constant. What is worth asserting is
the property that constant has to hold for Phase 1 to be a drop-in replacement: the box
is in **normalized page fractions**, so it is the same box on a 6000x200 raster as on a
200x6000 one, and nothing downstream may read a pixel out of it.

Each test names the change that turns it red. A probe nobody has run is not evidence
(B-009), and a probe drawn from the implementation's own design tests the design's
intent rather than its coverage (B-007).
"""

from __future__ import annotations

import asyncio
import inspect
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, cast

import pytest

from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.adapters.layout import PassthroughLayoutAnalyzer
from stepkit_core.adapters.layout import passthrough as layout_module
from stepkit_core.adapters.layout.passthrough import layout_stage
from stepkit_core.domain import Guide, Page, Region, RegionKind
from stepkit_core.ports import BlobStore, LayoutAnalyzer
from stepkit_core.store.repositories import StageOutput, StageOutputRepository

# A Letter page at 200 DPI, and two shapes nothing in this project would produce by
# accident. The extreme pair is the point: a bbox derived from pixel extents, or from an
# aspect ratio, cannot be (0, 0, 1, 1) for both.
LETTER_AT_200_DPI = (1700, 2200)
VERY_WIDE = (6000, 200)
VERY_TALL = (200, 6000)

PNG = "image/png"
DIGEST = "a" * 64


def guide_for(blob_key: str = DIGEST) -> Guide:
    return Guide(source_filename="manual.pdf", source_blob_key=blob_key, public_slug="slug1234")


async def store_pages(
    store: BlobStore, guide_id: uuid.UUID, sizes: list[tuple[int, int]]
) -> list[Page]:
    """Real blobs for real digests: the stage fetches these back through the port."""
    pages: list[Page] = []
    for ordinal, (width, height) in enumerate(sizes, start=1):
        ref = await store.put(f"raster for page {ordinal}".encode(), PNG)
        pages.append(
            Page(
                guide_id=guide_id,
                ordinal=ordinal,
                width_px=width,
                height_px=height,
                image_blob_key=ref.key,
            )
        )
    return pages


class ReadingRepository:
    """Serves what earlier stages wrote; anything else is the stage writing (D-018).

    A stage *may* read the repository -- `StageFn` passes it in for exactly that -- so a
    blanket `__getattr__` raise of the kind `test_adapters_ingest_pdf.py` uses would be
    wrong here. Every other attribute, `replace` and the session included, raises.
    """

    def __init__(self, pages: list[Page], regions: list[Region] | None = None) -> None:
        self._pages = pages
        self._regions = regions or []

    async def list_pages(self, guide_id: uuid.UUID) -> list[Page]:
        return [page for page in self._pages if page.guide_id == guide_id]

    async def list_regions(self, guide_id: uuid.UUID) -> list[Region]:
        return list(self._regions)

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(
            f"the LAID_OUT stage called StageOutputRepository.{name}; a stage returns a "
            "StageOutput and the runner is the only committer (D-017, D-018)"
        )


class RecordingAnalyzer:
    """Records the bytes it was handed, so "the stage fetched the raster" is observable."""

    def __init__(self) -> None:
        self.seen: list[tuple[int, bytes]] = []

    async def analyze(self, page: Page, image: bytes) -> list[Region]:
        self.seen.append((page.ordinal, image))
        return []


# --------------------------------------------------------------------------- AC1


async def test_passthrough_layout_analyzer_satisfies_the_layout_analyzer_port() -> None:
    """AC1, and an honest statement of what the `isinstance` half does not prove.

    `LayoutAnalyzer` is `@runtime_checkable`, and a runtime-checkable Protocol compares
    **method names only**. An object with `analyze(self)` taking no arguments passes the
    `isinstance` below, so that line alone is close to worthless as a conformance proof.
    The signature comparison is what carries it: parameter names, kinds and annotations
    are read off both the port and the adapter and must match exactly.

    Red if `analyze` is renamed or removed (the `isinstance`), if a parameter is renamed,
    reordered, dropped or re-annotated, or if the return annotation drifts (the
    signature). Still blind to behaviour, which is what every test below covers.
    """
    analyzer = PassthroughLayoutAnalyzer()
    assert isinstance(analyzer, LayoutAnalyzer)

    port = inspect.signature(LayoutAnalyzer.analyze)
    adapter = inspect.signature(PassthroughLayoutAnalyzer.analyze)
    assert str(adapter) == str(port), (
        f"PassthroughLayoutAnalyzer.analyze{adapter} does not match LayoutAnalyzer.analyze{port}; "
        "runtime_checkable only compares method names, so this is the half that can fail"
    )


# --------------------------------------------------------------------------- AC3


@pytest.mark.parametrize("size", [LETTER_AT_200_DPI, VERY_WIDE, VERY_TALL])
async def test_one_full_page_diagram_region_whatever_the_page_shape(size: tuple[int, int]) -> None:
    """AC3: exactly one region, kind `diagram`, covering the whole page.

    The non-square sizes are the point. `BBox` is normalized `[0, 1]`, so an
    implementation that reported pixel extents would raise a `ValidationError` on
    `x1=6000`, and one that scaled by an aspect ratio would report `(0, 0, 1, 0.033)` for
    the wide page. Both are green against a square, default-sized fixture.

    Red if the analyzer emits zero or several regions, if the kind is not `diagram`, if
    the box stops covering the full page, or if its coordinates are ever derived from
    `width_px`/`height_px` rather than being page fractions.
    """
    page = Page(
        guide_id=uuid.uuid4(),
        ordinal=1,
        width_px=size[0],
        height_px=size[1],
        image_blob_key=DIGEST,
    )

    regions = await PassthroughLayoutAnalyzer().analyze(page, b"raster")

    assert len(regions) == 1, f"expected one region per page, got {len(regions)}"
    region = regions[0]
    assert region.kind is RegionKind.DIAGRAM
    assert region.page_id == page.id
    assert (region.bbox.x0, region.bbox.y0, region.bbox.x1, region.bbox.y1) == (0.0, 0.0, 1.0, 1.0)
    assert (region.bbox.width, region.bbox.height) == (1.0, 1.0)


async def test_the_region_is_identical_on_a_wide_and_a_tall_page() -> None:
    """The normalization invariant stated as a relation rather than as two constants.

    Red if the bbox ever becomes a function of the raster's shape -- which is the single
    most likely defect when Phase 1 replaces this adapter with one that really does
    measure pixels and forgets to divide.
    """
    analyzer = PassthroughLayoutAnalyzer()
    wide = Page(
        guide_id=uuid.uuid4(), ordinal=1, width_px=6000, height_px=200, image_blob_key=DIGEST
    )
    tall = Page(
        guide_id=uuid.uuid4(), ordinal=1, width_px=200, height_px=6000, image_blob_key=DIGEST
    )

    (wide_region,) = await analyzer.analyze(wide, b"")
    (tall_region,) = await analyzer.analyze(tall, b"")

    assert wide_region.bbox == tall_region.bbox


# --------------------------------------------------------------------------- D-018


async def test_the_layout_stage_returns_region_rows_and_no_patches(tmp_path: Path) -> None:
    """D-018/D-020.4: LAID_OUT creates rows in a table it owns and patches nothing.

    Red if the stage returns a bare sequence, if it patches rows an earlier stage made,
    if it writes to the database itself -- the repository it is handed raises on every
    attribute except the two reads a stage is entitled to -- or if `StageOutput` stops
    being frozen.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    guide = guide_for()
    pages = await store_pages(store, guide.id, [LETTER_AT_200_DPI, VERY_WIDE, VERY_TALL])

    stage = layout_stage(PassthroughLayoutAnalyzer(), store)
    output = await stage(guide, cast(StageOutputRepository, ReadingRepository(pages)))

    assert isinstance(output, StageOutput)
    assert tuple(output.patches) == ()
    assert [type(row) for row in output.rows] == [Region, Region, Region]
    assert [cast(Region, row).page_id for row in output.rows] == [page.id for page in pages]


async def test_the_layout_stage_hands_each_analyzer_call_that_pages_own_raster(
    tmp_path: Path,
) -> None:
    """The stage fetches the blob each `Page` names, and pairs it with that page.

    Red if the stage passes empty bytes, the source PDF, or page N's raster to page M --
    a mismatch no assertion on the returned rows could see, because this adapter ignores
    the image entirely and Phase 1's will not.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    guide = guide_for()
    pages = await store_pages(store, guide.id, [LETTER_AT_200_DPI, VERY_WIDE])
    analyzer = RecordingAnalyzer()

    stage = layout_stage(cast(LayoutAnalyzer, analyzer), store)
    await stage(guide, cast(StageOutputRepository, ReadingRepository(pages)))

    assert sorted(analyzer.seen) == [
        (1, b"raster for page 1"),
        (2, b"raster for page 2"),
    ]


async def test_the_layout_stage_analyses_pages_concurrently(tmp_path: Path) -> None:
    """`ports/layout.py` requires the pages to be in flight at once, not a `for` loop.

    The port's docstring says so outright: a Phase 1 DocLayout-YOLO adapter micro-batches
    pages onto the GPU and can only do that with several calls live. A sequential loop
    satisfies the signature perfectly and forecloses it silently, which is why it is
    probed rather than trusted.

    Red if the stage awaits each `analyze` in turn: the first call then never returns,
    because it is waiting for a third page that will not be started, and the bounded wait
    raises `TimeoutError`.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    guide = guide_for()
    pages = await store_pages(store, guide.id, [LETTER_AT_200_DPI] * 3)
    all_arrived = asyncio.Event()
    arrived = 0

    async def analyze(page: Page, image: bytes) -> list[Region]:
        nonlocal arrived
        arrived += 1
        if arrived == len(pages):
            all_arrived.set()
        await all_arrived.wait()
        return []

    analyzer = cast(LayoutAnalyzer, type("Barrier", (), {"analyze": staticmethod(analyze)})())
    stage = layout_stage(analyzer, store)

    await asyncio.wait_for(
        stage(guide, cast(StageOutputRepository, ReadingRepository(pages))), timeout=5.0
    )

    assert arrived == len(pages)


# --------------------------------------------------------------------------- D-015


def test_importing_the_layout_adapter_does_not_import_the_pdf_parser() -> None:
    """This stage is pure CPU and reads no PDF, so nothing here may pull the parser in.

    `PAGE_CONTENT_TYPE` lives in `domain/page.py` precisely so the three layers that need
    it share one literal (D-023.5). Taking it from `adapters/ingest/pdf.py` instead made
    `pymupdf` -- and with it the whole D-022 ML closure, `onnxruntime` and `numpy` -- a
    hard import dependency of a module that never parses a byte, and tied the layout
    stage to a stand-in written to be deleted.

    Measured in a subprocess, because by the time this file is imported the suite has
    already imported the ingest adapter and `sys.modules` cannot tell who asked.

    Red if any module under `adapters/layout/` imports from `adapters/ingest/pdf.py`
    again: the three names below come back, and the sentence prints them.
    """
    heavy = ("pymupdf", "onnxruntime", "numpy", "networkx")
    program = (
        "import sys; import stepkit_core.adapters.layout.passthrough; "
        f"print(','.join(m for m in {heavy!r} if m in sys.modules))"
    )
    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True
    )
    pulled = result.stdout.strip()
    assert pulled == "", (
        f"importing the layout adapter also imported {pulled}; this stage parses no PDF "
        "and must not drag the ingest adapter's dependency closure in (D-022, D-023.5)"
    )


# --------------------------------------------------------------------------- AC5


def test_the_module_docstring_declares_the_phase_0_standin_and_its_replacement() -> None:
    """AC5. The docstring is the contract a reader meets first, so it is asserted.

    Red if the module is ever presented as a real layout analyzer, or if the Phase 1
    replacement stops being named -- which is what stops this file being mistaken for
    something worth improving in place.
    """
    # Whitespace-normalised: the claim is the sentence, not where it happens to wrap.
    docstring = " ".join((layout_module.__doc__ or "").split())
    assert "Phase 0" in docstring
    assert "stand-in" in docstring
    assert "Docling" in docstring
    assert "DocLayout-YOLO" in docstring
