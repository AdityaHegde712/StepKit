"""The draft assembler: persisted rows in, one validated `GuideDocument` out (P0-09).

Everything in this file is provable without a database, which is deliberate (B-008): an
integration test has a long prologue -- container, migration, fixture rows -- and any
defect in that prologue masks every assertion behind it. The three acceptance criteria
that are *about* the document rather than about the pipeline are therefore asserted here,
against a repository stub, and `test_pipeline_publish.py` carries only what genuinely
needs a server.

Each test names the change that turns it red (B-009).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from stepkit_core.adapters.ingest.pdf import MAX_PAGES
from stepkit_core.domain import (
    BBox,
    DocumentPart,
    DocumentStep,
    Guide,
    GuideDocument,
    Page,
    Part,
    Region,
    RegionKind,
    Step,
)
from stepkit_core.pipeline.draft import (
    MAX_DOCUMENT_STEPS,
    DraftInvalid,
    assemble_document,
    draft_stage,
)
from stepkit_core.ports import BlobRef, BlobStore
from stepkit_core.store.repositories import StageOutput, StageOutputRepository

GOLDEN = Path(__file__).parent / "golden" / "guide_document.json"

# Fixed so the golden file is a property of the shape and not of the clock or of
# `uuid4`. A golden written from values the test generates afresh each run can only
# ever pin the fields it already agrees with.
GUIDE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
PAGE_IDS = [uuid.UUID(f"22222222-2222-4222-8222-22222222220{n}") for n in range(1, 4)]
REGION_IDS = [uuid.UUID(f"33333333-3333-4333-8333-33333333330{n}") for n in range(1, 4)]
STEP_IDS = [uuid.UUID(f"44444444-4444-4444-8444-44444444440{n}") for n in range(1, 4)]
FIXED_TIME = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
# The *guide* is created with the same instant carrying a non-UTC offset, and that is
# what makes the golden file carry the normalisation rather than merely be compatible
# with it. With a UTC fixture, `astimezone(UTC)` is a no-op and the golden's bytes are
# identical whether or not the validator exists -- so the claim that removing it turns
# the golden red was untrue for exactly the reason the golden was written to catch.
GUIDE_CREATED_AT = FIXED_TIME.astimezone(timezone(timedelta(hours=5, minutes=30)))

SOURCE_KEY = "1" * 64
PAGE_KEYS = ["a" * 64, "b" * 64, "c" * 64]
PNG = "image/png"
BASE_URL = "/blobs"


def guide_for() -> Guide:
    return Guide(
        id=GUIDE_ID,
        source_filename="billy.pdf",
        source_blob_key=SOURCE_KEY,
        public_slug="k7xq2m9p",
        created_at=GUIDE_CREATED_AT,
        updated_at=GUIDE_CREATED_AT,
    )


def pages_for(count: int = 3) -> list[Page]:
    return [
        Page(
            id=PAGE_IDS[index],
            guide_id=GUIDE_ID,
            ordinal=index + 1,
            width_px=1700,
            height_px=2200,
            image_blob_key=PAGE_KEYS[index],
        )
        for index in range(count)
    ]


def regions_for(pages: list[Page]) -> list[Region]:
    return [
        Region(
            id=REGION_IDS[index],
            page_id=page.id,
            kind=RegionKind.DIAGRAM,
            bbox=BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0),
        )
        for index, page in enumerate(pages)
    ]


def steps_for(pages: list[Page], regions: list[Region]) -> list[Step]:
    return [
        Step(
            id=STEP_IDS[index],
            guide_id=GUIDE_ID,
            ordinal=index + 1,
            instruction_text=None,
            region_ids=[regions[index].id],
        )
        for index in range(len(pages))
    ]


class ReadingRepository:
    """Serves what earlier stages wrote; every other attribute is a write (D-018).

    `__getattr__` is the probe for "the draft stage writes nothing": a stage that called
    `replace` -- or any other method -- fails here with a sentence naming it, rather than
    quietly committing through a repository the runner is supposed to own.
    """

    def __init__(
        self,
        pages: list[Page],
        regions: list[Region],
        steps: list[Step],
        parts: list[Part] | None = None,
    ) -> None:
        self._pages = pages
        self._regions = regions
        self._steps = steps
        self._parts = parts or []

    async def list_pages(self, guide_id: uuid.UUID) -> list[Page]:
        return list(self._pages)

    async def list_regions(self, guide_id: uuid.UUID) -> list[Region]:
        return list(self._regions)

    async def list_steps(self, guide_id: uuid.UUID) -> list[Step]:
        return list(self._steps)

    async def list_parts(self, guide_id: uuid.UUID) -> list[Part]:
        return list(self._parts)

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(
            f"the DRAFTED stage called StageOutputRepository.{name}; a stage returns a "
            "StageOutput and the runner is the only committer (D-017, D-018)"
        )


class UrlOnlyStore:
    """A `BlobStore` that can address a blob and cannot read one.

    `get` raising is the assertion that assembly never fetches page bytes: the document
    carries URLs, so a draft stage that downloaded every raster to build a payload that
    only names them would be doing the work twice and would fail here.
    """

    def __init__(self, base_url: str = BASE_URL) -> None:
        self._base_url = base_url.rstrip("/")

    async def put(self, data: bytes, content_type: str) -> BlobRef:
        raise AssertionError("the DRAFTED stage stored a blob; it assembles, it does not write")

    async def get(self, ref: BlobRef) -> bytes:
        raise AssertionError(
            "the DRAFTED stage read blob bytes; the document carries addresses, not images"
        )

    def url(self, ref: BlobRef) -> str:
        return f"{self._base_url}/{ref.key}"


def repository_for(
    pages: list[Page], regions: list[Region], steps: list[Step], parts: list[Part] | None = None
) -> StageOutputRepository:
    return cast("StageOutputRepository", ReadingRepository(pages, regions, steps, parts))


def store_for() -> BlobStore:
    return cast("BlobStore", UrlOnlyStore())


async def assemble_default(steps: list[Step] | None = None) -> GuideDocument:
    pages = pages_for()
    regions = regions_for(pages)
    return await assemble_document(
        guide_for(),
        repository_for(pages, regions, steps if steps is not None else steps_for(pages, regions)),
        store_for(),
    )


# --------------------------------------------------------------------------- AC1


async def test_the_document_carries_the_guide_metadata_the_player_needs() -> None:
    """AC1, metadata half.

    Red if any of these four fields stops being copied onto the document -- the slug in
    particular, which is what `/g/{slug}` and a printed QR code resolve through.
    """
    document = await assemble_default()
    assert document.guide_id == GUIDE_ID
    assert document.public_slug == "k7xq2m9p"
    assert document.source_filename == "billy.pdf"
    assert document.created_at == FIXED_TIME


async def test_each_step_carries_the_url_of_the_page_its_regions_lie_on() -> None:
    """AC1, image half. The pairing is the claim, not the count.

    Every page has a *different* digest, so a step that addressed the wrong page -- or
    every step addressing page 1 -- fails here. A fixture where all three pages shared a
    blob key would be green for a draft assembler that ignored regions entirely.

    Red if the region -> page -> blob-key walk is replaced by anything that does not
    follow the step's own `region_ids`.
    """
    document = await assemble_default()
    assert [step.image_urls for step in document.steps] == [
        (f"{BASE_URL}/{PAGE_KEYS[0]}",),
        (f"{BASE_URL}/{PAGE_KEYS[1]}",),
        (f"{BASE_URL}/{PAGE_KEYS[2]}",),
    ]


async def test_the_parts_list_is_present_and_empty_in_phase_zero() -> None:
    """AC1, parts half. Present so the player's contract does not change in Phase 2.

    Red if `parts` is dropped from the document, or if it stops reading `list_parts` --
    the second half is what the non-empty case below proves.
    """
    document = await assemble_default()
    assert document.parts == ()


async def test_parts_are_carried_through_when_a_stage_has_produced_some() -> None:
    """The other half of the one above: `parts == ()` alone is green for a hard-coded `()`.

    Red if `assemble_document` returns a literal empty tuple instead of reading the
    ENRICHED stage's rows.
    """
    pages = pages_for()
    regions = regions_for(pages)
    part = Part(guide_id=GUIDE_ID, name="15mm cam lock", quantity=8, identifier="100347")
    document = await assemble_document(
        guide_for(),
        repository_for(pages, regions, steps_for(pages, regions), [part]),
        store_for(),
    )
    assert [(p.name, p.quantity, p.identifier) for p in document.parts] == [
        ("15mm cam lock", 8, "100347")
    ]


async def test_steps_are_ordered_by_ordinal_not_by_the_order_the_repository_returned() -> None:
    """AC1, ordering half, proven by handing them over out of order.

    A fixture already in order, given to code that preserves input order, asserts nothing
    about ordering at all. Red if the sort is removed.
    """
    pages = pages_for()
    regions = regions_for(pages)
    steps = steps_for(pages, regions)
    document = await assemble_default(steps=[steps[2], steps[0], steps[1]])
    assert [step.ordinal for step in document.steps] == [1, 2, 3]
    assert [step.image_urls[0] for step in document.steps] == [
        f"{BASE_URL}/{key}" for key in PAGE_KEYS
    ]


async def test_the_instruction_is_carried_as_absent_rather_than_as_the_placeholder() -> None:
    """D-014.4. `None` is "no enricher has run"; the placeholder is a display fallback.

    Red if the assembler writes `step.display_instruction` into the payload, which would
    make an unenriched guide indistinguishable from one enriched to that literal string.
    """
    document = await assemble_default()
    assert [step.instruction is None for step in document.steps] == [True, True, True]


# --------------------------------------------------------------------------- AC2
#
# Three independent probes, each failing for its own reason, each naming the offending
# ordinal or page. "Invalid document" would be a message a reviewer cannot act on.


def document_with(ordinals: list[int], parts: tuple[DocumentPart, ...] = ()) -> GuideDocument:
    return GuideDocument(
        guide_id=GUIDE_ID,
        public_slug="k7xq2m9p",
        source_filename="billy.pdf",
        created_at=FIXED_TIME,
        steps=tuple(
            DocumentStep(ordinal=ordinal, instruction=None, image_urls=("/blobs/x",))
            for ordinal in ordinals
        ),
        parts=parts,
    )


def test_a_gap_in_the_step_ordinals_is_refused_and_names_the_missing_ordinal() -> None:
    """AC2. Steps 1, 2, 4: the player would render "step 3 of 3" and skip an instruction.

    Red if the contiguity check is removed from `GuideDocument`.
    """
    with pytest.raises(ValidationError, match=r"ordinal 3 is missing"):
        document_with([1, 2, 4])


def test_a_duplicate_step_ordinal_is_refused_and_names_the_duplicate() -> None:
    """AC2, and a different defect from the gap: the count is right and a step is lost.

    A check written as `len(steps) == max(ordinal)` passes [1, 2, 2, 4]; this one does
    not. Red if the duplicate check is removed, or weakened to a count comparison.
    """
    with pytest.raises(ValidationError, match=r"ordinal 2 appears 2 times"):
        document_with([1, 2, 2, 4])


def test_step_ordinals_must_start_at_one() -> None:
    """AC2. [2, 3] is neither a gap in the middle nor a duplicate, and is still wrong.

    Red if contiguity is checked pairwise (`each ordinal is the last plus one`) without
    anchoring the first one.
    """
    with pytest.raises(ValidationError, match=r"ordinal 1 is missing"):
        document_with([2, 3])


async def test_a_step_whose_page_produced_no_regions_is_refused_and_names_the_page() -> None:
    """AC2, the case P0-08 deliberately left here.

    `OnePageOneStepSegmenter` keeps a page with no regions as a step with empty
    `region_ids`, because a step count that silently disagrees with the page count is the
    harder failure to notice. This is where that becomes an error -- and it must name the
    *page*, which is the thing a reviewer can look at, not just the step.

    Red if the empty-image check is removed from `assemble_document`; the document would
    then carry a step with no picture and the player would render a blank screen.
    """
    pages = pages_for()
    regions = [region for region in regions_for(pages) if region.page_id != pages[1].id]
    steps = [
        Step(id=STEP_IDS[0], guide_id=GUIDE_ID, ordinal=1, region_ids=[regions[0].id]),
        Step(id=STEP_IDS[1], guide_id=GUIDE_ID, ordinal=2, region_ids=[]),
        Step(id=STEP_IDS[2], guide_id=GUIDE_ID, ordinal=3, region_ids=[regions[1].id]),
    ]
    with pytest.raises(DraftInvalid, match=r"[Ss]tep 2 .*page 2"):
        await assemble_document(guide_for(), repository_for(pages, regions, steps), store_for())


async def test_a_step_pointing_at_a_region_that_no_longer_exists_is_refused() -> None:
    """The other way a step ends up with no picture (`store/models.py`: `region_ids` has
    no referential integrity, so a re-run of LAID_OUT can orphan one).

    Red if the image walk silently drops unknown region ids and leaves the step in.
    """
    pages = pages_for()
    regions = regions_for(pages)
    steps = steps_for(pages, regions)
    orphan = uuid.UUID("55555555-5555-4555-8555-555555555555")
    steps[1] = steps[1].model_copy(update={"region_ids": [orphan]})
    with pytest.raises(DraftInvalid, match=r"[Ss]tep 2"):
        await assemble_document(guide_for(), repository_for(pages, regions, steps), store_for())


async def test_a_guide_whose_steps_leave_a_page_unshown_is_refused_and_names_the_page() -> None:
    """Every page must be reachable through some step, and nothing else checks that.

    All of this module's other rules are properties of the *step list* -- gaps,
    duplicates, start-at-one, a step with no picture, a dangling region id, an empty
    guide. None of them relates the steps to the pages, so a SEGMENTED output covering
    pages 1 and 2 of 3 validates, drafts and publishes with a page silently missing: the
    step ordinals are a contiguous 1..2, every step has a picture, and the reviewer is
    told nothing. A dropped page is the failure that looks most like a shorter manual.

    The refusal lives in the assembler and not on `GuideDocument` for D-023.3's reason:
    the message has to name a *page ordinal*, and the document carries no pages.

    Red if the page-coverage check is removed from `assemble_document`.
    """
    pages = pages_for()
    regions = regions_for(pages)
    steps = steps_for(pages, regions)[:2]
    with pytest.raises(DraftInvalid, match=r"page 3"):
        await assemble_document(guide_for(), repository_for(pages, regions, steps), store_for())


async def test_a_step_that_resolves_only_some_of_its_regions_is_refused() -> None:
    """The partial case, which is the likelier shape and was the silent one.

    The test above replaces a step's whole `region_ids` with one orphan, so the refusal
    it proves is the all-dangling one. A D-019 cascade orphans *some* ids -- an upstream
    re-run deletes the pages a few regions hung off -- and Phase 1 puts several regions
    in one step, so `[valid, orphaned]` is the shape to expect. Skipping the unresolved
    id leaves the step with one picture where it references two: the player renders a
    step that is quietly missing half its illustration, and `ORPHANED_REGIONS_MESSAGE`
    describes exactly that and never fires for it.

    Red if `_image_urls` goes back to `continue`-ing past an unresolved id and the
    refusal fires only when every id fails.
    """
    pages = pages_for()
    regions = regions_for(pages)
    steps = steps_for(pages, regions)
    orphan = uuid.UUID("55555555-5555-4555-8555-555555555555")
    steps[1] = steps[1].model_copy(update={"region_ids": [regions[1].id, orphan]})
    with pytest.raises(DraftInvalid, match=r"[Ss]tep 2"):
        await assemble_document(guide_for(), repository_for(pages, regions, steps), store_for())


async def test_a_guide_with_no_steps_at_all_is_refused() -> None:
    """An empty guide validates vacuously against every rule above.

    Red if the emptiness check is removed: the pipeline would report DRAFTED for a
    manual it extracted nothing from, which is the failure that looks most like success.
    """
    pages = pages_for()
    with pytest.raises(DraftInvalid, match=r"no steps"):
        await assemble_document(
            guide_for(), repository_for(pages, regions_for(pages), []), store_for()
        )


async def test_assembly_refuses_a_gap_produced_by_the_rows_themselves() -> None:
    """AC2 end to end: the model's rule must be reachable from the assembler.

    The three ordinal probes above construct a `GuideDocument` directly, which is the
    only way to aim one assertion at one rule. This one proves the path from persisted
    rows to that rule is actually wired -- red if `assemble_document` builds the payload
    with `model_construct`, or with validation switched off.

    The exception is `DraftInvalid` and not `ValidationError`: everything an operator can
    act on leaves this module wearing one type, and the validator's own sentence is
    carried through so the ordinal is still named. The raw `ValidationError` stays as the
    `__cause__`.
    """
    pages = pages_for()
    regions = regions_for(pages)
    steps = steps_for(pages, regions)
    steps[2] = steps[2].model_copy(update={"ordinal": 4})
    with pytest.raises(DraftInvalid, match=r"ordinal 3 is missing"):
        await assemble_document(guide_for(), repository_for(pages, regions, steps), store_for())


# --------------------------------------------------------------------------- AC3


def test_timestamps_in_the_document_are_normalised_to_utc() -> None:
    """AC3's precondition, and a property of the payload rather than of the test.

    D-014's consequence note is explicit: timestamps round-trip preserving their original
    offset, so two payloads for the same instant differ textually. A published document is
    compared byte for byte (AC6) and pinned by a golden file, so the offset is normalised
    *in the model* -- the test does not get to do it, because the version in the database
    is what a QR code resolves to and it must be stable on its own.

    Red if the `astimezone(UTC)` validator is removed: the two dumps below then differ in
    their offset suffix while naming the same instant.
    """
    kolkata = timezone(timedelta(hours=5, minutes=30))
    same_instant = GuideDocument(
        guide_id=GUIDE_ID,
        public_slug="k7xq2m9p",
        source_filename="billy.pdf",
        created_at=FIXED_TIME.astimezone(kolkata),
        steps=(DocumentStep(ordinal=1, instruction=None, image_urls=("/blobs/x",)),),
    )
    utc = same_instant.model_copy(update={"created_at": FIXED_TIME})
    assert "+05:30" not in same_instant.model_dump_json()
    assert same_instant.model_dump_json() == utc.model_dump_json()


async def test_the_assembled_document_matches_the_golden_file() -> None:
    """AC3. The golden pins the *shape*: field names, nesting, order and types.

    What turns it red, concretely: renaming or reordering any field of `GuideDocument`,
    `DocumentStep` or `DocumentPart`; adding one; changing a UUID or datetime's
    serialised form; dropping the UTC normalisation above -- which the guide fixture's
    `+05:30` offset is there to make true, since `astimezone(UTC)` over a UTC fixture is
    a no-op and the golden would be identical either way. Proven by doing one -- see the
    task report.

    The golden is compared as text, not as parsed JSON, because key order is part of the
    shape a client parses and a dict comparison is blind to it.
    """
    assert guide_for().created_at.utcoffset() != timedelta(0), (
        "the guide fixture must carry a non-UTC offset, or this golden cannot tell "
        "whether the document normalises timestamps -- see GUIDE_CREATED_AT"
    )
    document = await assemble_default()
    rendered = json.dumps(json.loads(document.model_dump_json()), indent=2, sort_keys=False) + "\n"
    assert rendered == GOLDEN.read_text(encoding="utf-8")


def test_the_golden_file_is_itself_a_valid_document() -> None:
    """A golden that no longer parses is a golden nobody can regenerate from.

    Red if the file is edited into something `GuideDocument` rejects.
    """
    restored = GuideDocument.model_validate_json(GOLDEN.read_text(encoding="utf-8"))
    assert [step.ordinal for step in restored.steps] == [1, 2, 3]


def test_the_document_round_trips_through_json_unchanged() -> None:
    """AC3. The payload is what a `GuideVersion` stores and what the player parses.

    Red if a field's serialised form stops being accepted by its own validator -- a
    `tuple` dumped as a list and rejected on the way back in, for instance.
    """
    document = document_with([1, 2, 3])
    assert GuideDocument.model_validate_json(document.model_dump_json()) == document


# --------------------------------------------------------------------------- AC5, in the model
#
# The database half is in `test_pipeline_publish.py`. These two are what make
# `frozen=True` mean something rather than merely be declared (M1 C2's class).


def test_the_document_cannot_be_reassigned_field_by_field() -> None:
    """Red if `model_config = ConfigDict(frozen=True)` is dropped from either model."""
    document = document_with([1, 2])
    with pytest.raises(ValidationError):
        document.public_slug = "somethingelse"
    with pytest.raises(ValidationError):
        document.steps[0].ordinal = 9


def test_the_steps_and_parts_collections_cannot_be_mutated_in_place() -> None:
    """The half `frozen=True` does *not* give you, and the reason the fields are tuples.

    A frozen model with a `list` field is frozen in name only: `document.steps.append(...)`
    succeeds and the published payload changes underneath an already-printed QR code.
    Red if `steps` or `parts` is declared as `list[...]` instead of `tuple[..., ...]`.
    """
    document = document_with([1, 2])
    assert isinstance(document.steps, tuple)
    assert isinstance(document.parts, tuple)
    with pytest.raises(AttributeError):
        document.steps.append(document.steps[0])  # type: ignore[attr-defined]
    with pytest.raises(TypeError):
        document.steps[0].image_urls[0] = "/blobs/elsewhere"  # type: ignore[index]

    # `parts` above is the field *default*, and pydantic does not validate defaults
    # (`DomainModel` sets no `validate_default`), so that attribute is the literal `()`
    # written in `document.py` whatever its annotation says: `parts: list[DocumentPart] =
    # ()` passes the isinstance check untouched. D-023.2 says the guarantee is probed by
    # trying to mutate, so the probe needs a document that actually carries a part.
    with_part = document_with([1], parts=(DocumentPart(name="15mm cam lock", quantity=8),))
    assert isinstance(with_part.parts, tuple)
    with pytest.raises(AttributeError):
        with_part.parts.append(with_part.parts[0])  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- D-018


async def test_the_draft_stage_returns_an_empty_stage_output_and_writes_nothing() -> None:
    """DRAFTED owns no table and patches no column, so its `StageOutput` is empty.

    `STAGE_OUTPUT_ROWS` deliberately excludes DRAFTED (`store/models.py`), and the runner
    raises if a stage that owns no table returns rows or patches -- so a draft stage that
    tried to persist its document through the repository would be rejected there. The
    document reaches the database through `GuideVersionRepository` at publish time, which
    is a human action and not a stage (D-017.2).

    Red if the stage starts returning rows, or calls any repository method other than the
    four reads -- `ReadingRepository.__getattr__` names the method in that case.
    """
    pages = pages_for()
    regions = regions_for(pages)
    stage = draft_stage(store_for())
    output = await stage(guide_for(), repository_for(pages, regions, steps_for(pages, regions)))
    assert isinstance(output, StageOutput)
    assert output.rows == ()
    assert output.patches == ()


async def test_the_draft_stage_assembles_and_therefore_validates() -> None:
    """AC4's unit half: the stage raises rather than returning a document nobody checked.

    The runner turns that raise into `FAILED`; see `test_pipeline_publish.py` for the
    status assertion against a real database.

    Red if `draft_stage` returns `StageOutput()` without calling `assemble_document`,
    which is the shape that makes every status assertion downstream green for nothing.
    """
    pages = pages_for()
    stage = draft_stage(store_for())
    with pytest.raises(DraftInvalid):
        await stage(guide_for(), repository_for(pages, regions_for(pages), []))


# --------------------------------------------------------------- SEC3: the step ceiling


def _wide_fixture(count: int) -> tuple[list[Page], list[Region], list[Step]]:
    """`count` pages, one region each, one step each -- Phase 0's shape, made large.

    Built here rather than from `pages_for`, which carries three fixed ids because the
    golden file pins them. Nothing in this probe is golden.
    """
    pages = [
        Page(
            guide_id=GUIDE_ID,
            ordinal=ordinal,
            width_px=1700,
            height_px=2200,
            image_blob_key=f"{ordinal:064x}",
        )
        for ordinal in range(1, count + 1)
    ]
    regions = [
        Region(page_id=page.id, kind=RegionKind.DIAGRAM, bbox=BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0))
        for page in pages
    ]
    steps = [
        Step(guide_id=GUIDE_ID, ordinal=index + 1, region_ids=[region.id])
        for index, region in enumerate(regions)
    ]
    return pages, regions, steps


async def test_a_document_with_more_steps_than_the_bound_is_refused() -> None:
    """SEC3. `GET /player/{slug}` assembles live rows for an unpublished drafted guide,
    on an unauthenticated route, with no ceiling on how many rows that is.

    The bound belongs here and not in the handler because a document the pipeline should
    never have produced must not be servable *or* publishable. Red if the check is
    removed: the assembler builds every step and the player serves them.
    """
    pages, regions, steps = _wide_fixture(MAX_DOCUMENT_STEPS + 1)

    with pytest.raises(DraftInvalid) as caught:
        await assemble_document(guide_for(), repository_for(pages, regions, steps), store_for())

    assert str(MAX_DOCUMENT_STEPS) in str(caught.value), str(caught.value)


async def test_a_document_at_exactly_the_bound_is_accepted() -> None:
    """The negative control: an off-by-one here refuses a legal guide for ever.

    Red if the comparison is written `>=`.
    """
    pages, regions, steps = _wide_fixture(MAX_DOCUMENT_STEPS)

    document = await assemble_document(
        guide_for(), repository_for(pages, regions, steps), store_for()
    )

    assert len(document.steps) == MAX_DOCUMENT_STEPS


def test_the_step_ceiling_is_a_multiple_of_the_ingestors_page_ceiling() -> None:
    """The two numbers are stated in two modules and must not drift (D-025.2's rule).

    `pipeline/` may not import `adapters/` (D-015), so `MAX_DOCUMENT_STEPS` cannot be
    derived from `MAX_PAGES` in the code. The relation is asserted instead, here, where
    a test may import both: four steps per page is well above anything a Phase 1
    segmenter that groups several steps onto a page would produce, and far below the
    unbounded number the route accepted before.

    Red if either constant moves without the other.
    """
    assert MAX_DOCUMENT_STEPS == 4 * MAX_PAGES
