"""The DRAFTED stage: persisted rows in, one validated `GuideDocument` out (P0-09).

Four stages before this one each wrote rows into a table they own. This one owns no
table. It reads what they wrote, flattens it into the single payload a player consumes,
and refuses the ones a player could not render.

**DRAFTED's `StageOutput` is empty, and that is a statement rather than an omission.**
D-018 gives a stage two slots: `rows`, for records in a table it owns, and `patches`, for
fields it writes onto rows an earlier stage made. DRAFTED fills neither.

* It owns no table. `STAGE_OUTPUT_ROWS` (`store/models.py`) deliberately excludes
  DRAFTED, and the runner raises if a stage with no table returns anything -- so a draft
  stage that tried to persist its document through `replace` would be rejected at the
  seam, not silently dropped.
* It patches no field. Nothing it computes belongs on a `Step`, a `Page` or a `Region`:
  the document is a *view* of those rows, and writing a denormalised copy back onto them
  would be two representations of one fact, drifting the first time either is re-run.
* The document therefore reaches the database at **publish** time and nowhere else, as
  the frozen payload of a `GuideVersion` (AC5). Publishing is a human approval and not a
  stage (D-017.2), so DRAFTED cannot be the thing that writes it -- if it were, every
  re-run of DRAFTED would mint a version, and D-007 makes re-runs routine.

What the stage *does* produce is the validation itself. The assembly runs inside the
runner's transaction; it either returns a document that satisfies every rule here, in
which case the runner advances the guide to `DRAFTED`, or it raises, in which case the
transaction rolls back and the guide lands on `FAILED` carrying the reason (AC4). The
status is the output.

**Every refusal names something a reviewer can look at.** A step with no picture names
the *page* that produced no regions -- which is the case P0-08 deliberately left here,
because it keeps a page with no regions as a step with empty `region_ids` rather than
dropping it silently. A misnumbered guide names the ordinal. "This document is invalid"
would be a message with no next action in it.

**One rule here is about the pages rather than about the steps.** Everything the model
checks, and most of what this module checks, is a property of the step list. A SEGMENTED
output that covers pages 1 and 2 of 3 satisfies all of it -- contiguous ordinals, a
picture on every step -- and publishes a manual with a page missing and nothing said. So
the assembler also asserts the one relation that spans both lists: every page is shown
by some step.
"""

from __future__ import annotations

import uuid
from typing import Final

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_core.domain import (
    PAGE_CONTENT_TYPE,
    DocumentPart,
    DocumentStep,
    Guide,
    GuideDocument,
    GuideStatus,
    GuideVersion,
    Page,
    Region,
    Step,
)
from stepkit_core.pipeline.runner import StageFn
from stepkit_core.pipeline.transitions import check_transition
from stepkit_core.ports import BlobRef, BlobStore
from stepkit_core.store.repositories import (
    GuideNotFoundError,
    GuideRepository,
    GuideVersionRepository,
    StageOutput,
    StageOutputRepository,
)

__all__ = [
    "MAX_DOCUMENT_STEPS",
    "DraftInvalid",
    "assemble_document",
    "draft_stage",
    "publish_guide",
]

#: The most steps a document this pipeline produced can legitimately have (SEC3).
#:
#: `GET /player/{slug}` assembles live rows for a guide that is DRAFTED and not yet
#: published, on a route a printed QR code points at and nobody authenticates for, so
#: "how much work can one request ask for" has to have an answer that is not "however
#: many rows are in the table".
#:
#: Derived from `MAX_PAGES` (500, `adapters/ingest/pdf.py`), which is the only thing
#: upstream that bounds how large a guide can get: four steps per page is well above
#: anything a Phase 1 segmenter that groups several steps onto one page would produce,
#: and 2000 steps is already a document no reviewer would approve. It is re-stated here
#: rather than imported because `pipeline/` may not import `adapters/` (D-015); the
#: relation is pinned by `test_the_step_ceiling_is_a_multiple_of_the_ingestors_page_ceiling`,
#: so the two numbers cannot drift silently -- the same device D-025.2 uses for the two
#: upload bounds.
#:
#: A constant and not a setting, for D-021.1's reason: what a deployment will spend on
#: an anonymous request is a decision with a test, not a knob.
MAX_DOCUMENT_STEPS: Final = 2000

NO_STEPS_MESSAGE = (
    "This guide has no steps, so there is nothing to show. The manual may have no pages "
    "this pipeline could read."
)
NO_REGIONS_MESSAGE = (
    "Step {ordinal} has no image: nothing was detected on the page it came from. "
    "Pages with nothing detected on them: {pages}."
)
ORPHANED_REGIONS_MESSAGE = (
    "Step {ordinal} is missing {missing} of the {total} page areas it was built from: "
    "they are no longer part of this guide. Re-run the layout and segmentation stages."
)
TOO_MANY_STEPS_MESSAGE = (
    "This guide has {count} steps, and a guide may have at most {limit}. The "
    "segmentation stage produced a document no player should be asked to render."
)
UNSHOWN_PAGES_MESSAGE = (
    "No step shows these pages: {pages}. Every page of the manual must appear somewhere "
    "in the guide. Re-run the segmentation stage."
)


class DraftInvalid(Exception):  # noqa: N818
    """The persisted rows do not make a guide a player could render.

    Suffix-free to match `IllegalTransition`, `StageFailed` and `UnprocessablePdf`: the
    exceptions this project raises read as a family at every call site.

    Raised rather than returned, for `UnprocessablePdf`'s reason: a stage that reported
    success with an unrenderable document would advance the guide to `DRAFTED` and the
    failure would surface on a reviewer's screen as a blank step.
    """

    #: `stepkit_core.errors.UserFacing` (D-021.3). Every message in this module is
    #: written for a reviewer and names a page or an ordinal, so the author's own
    #: sentence is the whole of what a reader should be told; `summarise_failure` stops
    #: its chain walk here rather than publishing the validator's internals -- pydantic's
    #: exception type and its documentation URL -- into `Guide.last_error`, which reaches
    #: an unauthenticated viewer.
    user_facing: bool = True


def _first_validation_message(exc: ValidationError) -> str:
    """The validator's own sentence, without the library's framing.

    `str(exc)` carries the model name, an error-count header, a `[type=value_error, ...]`
    tail and a `https://errors.pydantic.dev/...` URL. The URL would be scrubbed by
    `summarise_failure`'s redaction and the rest is noise to a reviewer, so the message
    the validator wrote is lifted out and the whole `ValidationError` stays as the
    `__cause__` for a local log handler.
    """
    errors = exc.errors()
    message = str(errors[0]["msg"]) if errors else str(exc)
    return message.removeprefix("Value error, ")


def _image_urls(
    step: Step, regions: dict[uuid.UUID, Region], pages: dict[uuid.UUID, Page], blobs: BlobStore
) -> tuple[tuple[str, ...], tuple[uuid.UUID, ...]]:
    """The addresses of the pictures this step draws from, and the ids that resolved to none.

    Deduplicated, because Phase 1 will put several regions of one page in one step and
    the player must not render the same raster twice. In Phase 0 a region covers a whole
    page, so this is the page image; Phase 1 replaces the page blob with a crop blob and
    nothing above this function changes.

    **Every unresolved id is reported, not only the case where they all fail.** An id
    that names no region -- or a region whose page is gone, which is D-019's cascade --
    is a picture the step references and the player will not get. Skipping it silently
    renders a step with fewer images than it was built from, which is a defect nothing
    downstream can see; the caller refuses the step instead, which is what
    `ORPHANED_REGIONS_MESSAGE` has always described.
    """
    urls: list[str] = []
    unresolved: list[uuid.UUID] = []
    for region_id in step.region_ids:
        region = regions.get(region_id)
        page = pages.get(region.page_id) if region is not None else None
        if page is None:
            unresolved.append(region_id)
            continue
        url = blobs.url(BlobRef(key=page.image_blob_key, content_type=PAGE_CONTENT_TYPE))
        if url not in urls:
            urls.append(url)
    return tuple(urls), tuple(unresolved)


async def assemble_document(
    guide: Guide, outputs: StageOutputRepository, blobs: BlobStore
) -> GuideDocument:
    """Build the guide's document from what the earlier stages persisted (AC1, AC2).

    Reads and never writes: the runner is the only committer (D-017), and this is called
    from inside its transaction.

    Raises `DraftInvalid` for every way the rows fail to make a guide -- no steps at all,
    a step with no picture, and the whole-collection ordinal rules `GuideDocument`
    enforces, which are re-raised here so one exception type leaves this module and the
    offending ordinal is still named.
    """
    pages = await outputs.list_pages(guide.id)
    regions = await outputs.list_regions(guide.id)
    steps = await outputs.list_steps(guide.id)
    parts = await outputs.list_parts(guide.id)

    if not steps:
        raise DraftInvalid(NO_STEPS_MESSAGE)
    # Before the per-step loop, so an over-sized document costs one comparison rather
    # than `len(steps)` region lookups and `len(steps)` model validations. This refusal
    # is also what keeps the bound honest on the *read* path: the player assembles live
    # rows for an unpublished drafted guide, so a document the pipeline should never
    # have produced must be unservable as well as unpublishable.
    if len(steps) > MAX_DOCUMENT_STEPS:
        raise DraftInvalid(
            TOO_MANY_STEPS_MESSAGE.format(count=len(steps), limit=MAX_DOCUMENT_STEPS)
        )

    page_by_id = {page.id: page for page in pages}
    region_by_id = {region.id: region for region in regions}
    # Named once here so the message below can point at the page rather than at the step,
    # which is what a reviewer actually opens. Computed from the rows, not assumed from
    # the step's position: P0-08's one-page-one-step mapping is a Phase 0 accident and
    # a Phase 1 segmenter will not preserve it.
    pages_with_regions = {region.page_id for region in regions}
    barren = [page.ordinal for page in pages if page.id not in pages_with_regions]

    document_steps: list[DocumentStep] = []
    # Sorted here, not trusted from the repository. `list_steps` orders by ordinal today;
    # a document whose order depended on that would be wrong the first time any caller
    # built the list another way, and the order is what the player paginates through.
    for step in sorted(steps, key=lambda step: step.ordinal):
        urls, unresolved = _image_urls(step, region_by_id, page_by_id, blobs)
        if unresolved:
            raise DraftInvalid(
                ORPHANED_REGIONS_MESSAGE.format(
                    ordinal=step.ordinal, missing=len(unresolved), total=len(step.region_ids)
                )
            )
        if not urls:
            raise DraftInvalid(
                NO_REGIONS_MESSAGE.format(
                    ordinal=step.ordinal,
                    pages=", ".join(f"page {ordinal}" for ordinal in barren) or "none",
                )
            )
        document_steps.append(
            DocumentStep(
                ordinal=step.ordinal,
                # Verbatim, never `display_instruction` (D-014.4) -- see `DocumentStep`.
                instruction=step.instruction_text,
                image_urls=urls,
            )
        )

    # Every rule above is a property of the *step list*. This one relates the steps back
    # to the pages, which nothing else does and `GuideDocument` cannot: a SEGMENTED
    # output covering pages 1 and 2 of 3 has contiguous ordinals and a picture on every
    # step, so it passes everything else and publishes a manual with a page missing.
    # It lives here and not on the model for D-023.3's reason -- the message names a page
    # ordinal, and the document carries no pages.
    shown = {
        region_by_id[region_id].page_id
        for step in steps
        for region_id in step.region_ids
        if region_id in region_by_id
    }
    unshown = [
        page.ordinal
        for page in sorted(pages, key=lambda page: page.ordinal)
        if page.id not in shown
    ]
    if unshown:
        raise DraftInvalid(
            UNSHOWN_PAGES_MESSAGE.format(pages=", ".join(f"page {ordinal}" for ordinal in unshown))
        )

    try:
        return GuideDocument(
            guide_id=guide.id,
            public_slug=guide.public_slug,
            source_filename=guide.source_filename,
            created_at=guide.created_at,
            steps=tuple(document_steps),
            parts=tuple(
                DocumentPart(name=part.name, quantity=part.quantity, identifier=part.identifier)
                for part in parts
            ),
        )
    except ValidationError as exc:
        raise DraftInvalid(_first_validation_message(exc)) from exc


def draft_stage(blobs: BlobStore) -> StageFn:
    """Adapt the assembler to the stage signature the runner calls (D-018, D-020.4).

    Returns an empty `StageOutput`. See the module docstring for why that is DRAFTED's
    whole output and not an oversight: the stage owns no table, patches no field, and the
    thing it produces -- a document that validates -- is recorded by the runner as the
    status advance.

    It takes a `BlobStore` and no adapter, because there is no port to swap here: the
    assembler is a pure function of the rows plus one address lookup, and inventing an
    `Assembler` Protocol with one implementation and no second candidate is the
    speculative generality D-008 forbids.
    """

    async def draft(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        await assemble_document(guide, outputs, blobs)
        return StageOutput()

    return draft


async def publish_guide(
    session: AsyncSession, guide_id: uuid.UUID, blobs: BlobStore
) -> GuideVersion:
    """Freeze the guide's current document into a new `GuideVersion` (AC5, PLAN.md 2.4 step 8).

    Assembles from the live rows **once**, here, and stores the result. Everything after
    this reads the stored payload, which is the whole of AC6: a later D-007 re-run of
    SEGMENTED changes the rows and cannot change what an already-printed QR code
    resolves to.

    **Only a drafted guide may be published, and the status is still not touched.**
    `PUBLISHED` is terminal in the transition table and publishing mints a version rather
    than advancing a state machine (D-017.1), so a published guide stays at `DRAFTED` and
    can be re-drafted and re-published. The entry check is nevertheless read off that
    same table: `DRAFTED -> PUBLISHED` is its only path into `PUBLISHED`, so
    `check_transition` already states "only a drafted guide may be published" and a
    second spelling here could drift from it. Without the check a guide at `SEGMENTED`,
    `ENRICHED` or `FAILED` is publishable whenever its rows happen to assemble -- and a
    version minted from rows the pipeline has just declared unrenderable is what a
    printed QR code then resolves to, permanently.

    Joins the caller's transaction and does not commit, exactly as `enqueue_stage` does
    (D-015.5): an API handler that publishes and writes an audit row must be able to make
    both land together.
    """
    guide = await GuideRepository(session).get(guide_id)
    if guide is None:
        raise GuideNotFoundError(str(guide_id))
    check_transition(guide.status, GuideStatus.PUBLISHED)
    document = await assemble_document(guide, StageOutputRepository(session), blobs)
    return await GuideVersionRepository(session).publish(guide_id, document)
