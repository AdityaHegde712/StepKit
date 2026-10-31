"""Repositories: domain models in, domain models out, SQLAlchemy neither way.

**The boundary.** A `Row`, `Result`, `Select`, `AsyncSession` or declarative instance
crossing a public method of one of these classes is a defect. Not a style preference: the
pipeline, the API and the worker all consume these return values, and an ORM instance
carries a live session with it, so a `Guide` that is really a `GuideRow` would issue
queries from inside a template render and raise once its session closed.
`test_store_boundary.py` checks the signatures and `test_store_repositories.py` checks the
objects actually returned, because an annotation can lie.

**The one deliberate exception is the constructor.** Each repository is built with the
caller's `AsyncSession` and never opens, commits or rolls back a transaction. That is the
entire mechanism behind D-015.5: P0-05's `JobQueue` is constructed with the *same*
session, so its `enqueue` lands in the same transaction as the status write here, and
P0-06's stage runner owns the single `async with session.begin()` that commits both.
`session.py` disables autobegin so that a method emitting outside that block raises
immediately rather than opening a transaction nobody commits.

**No `populate_existing` on the reads, deliberately.** A D-007 re-run writes the *same*
primary keys with new values (D-014.1), which is the classic way to be handed a stale
object out of SQLAlchemy's identity map. It cannot happen here, and the reason is the
boundary above rather than a flag: these methods convert each row to a domain model and
drop it, so nothing holds a strong reference and the weak identity map is empty by the
next read. That was measured, not assumed -- the guard was written first, then removed
after `test_rerunning_a_stage_with_identical_ids_overwrites_the_previous_rows` passed
without it. Keeping an option that changes nothing would be the speculative generality
D-008 forbids; the test is what stops the hazard coming back. If a future repository ever
returns or caches an ORM instance, that test is the one that will fail.

**Idempotence (D-007).** `StageOutputRepository.replace` deletes a stage's rows for one
guide and inserts the new ones on the same session, so the delete cannot outlive a failed
insert. The deletion scope is declared as data in `models.STAGE_OUTPUT_ROWS`.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Final

from sqlalchemy import Delete, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_core.clock import utc_now
from stepkit_core.domain import BBox, Guide, GuideStatus, Page, Part, Region, Step
from stepkit_core.store.models import (
    STAGE_OUTPUT_ROWS,
    Base,
    GuideRow,
    PageRow,
    PartRow,
    RegionRow,
    StepRow,
)

__all__ = [
    "GuideNotFoundError",
    "GuideRepository",
    "StageOutput",
    "StageOutputRepository",
]

#: Everything a pipeline stage may hand to `StageOutputRepository.replace`.
type StageOutput = Page | Region | Step | Part

# Which domain type each row-producing stage emits. Paired with `STAGE_OUTPUT_ROWS` in
# `models.py`: that one says what to delete, this one says what may be inserted. A stage
# missing from either mapping is rejected rather than silently writing nothing.
_STAGE_OUTPUT_TYPE: Final[Mapping[GuideStatus, type[StageOutput]]] = {
    GuideStatus.RASTERIZED: Page,
    GuideStatus.LAID_OUT: Region,
    GuideStatus.SEGMENTED: Step,
    GuideStatus.ENRICHED: Part,
}

# Bound on an unqualified listing. An API handler that forgets to page is a slow query
# against the whole table; a caller that needs more asks for more.
DEFAULT_LIST_LIMIT: Final = 100


class GuideNotFoundError(LookupError):
    """No guide with that id.

    A `LookupError` and not a bare `Exception`: the API layer maps it to 404, and P0-06
    must be able to tell "this guide is gone" apart from "the database is unreachable".
    """


def _guide_to_row(guide: Guide) -> GuideRow:
    return GuideRow(
        id=guide.id,
        source_filename=guide.source_filename,
        source_blob_key=guide.source_blob_key,
        public_slug=guide.public_slug,
        status=guide.status,
        last_error=guide.last_error,
        created_at=guide.created_at,
        updated_at=guide.updated_at,
    )


def _row_to_guide(row: GuideRow) -> Guide:
    return Guide(
        id=row.id,
        source_filename=row.source_filename,
        source_blob_key=row.source_blob_key,
        public_slug=row.public_slug,
        status=row.status,
        last_error=row.last_error,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _output_to_row(output: StageOutput) -> Base:
    """Map one domain stage output to its row. Exhaustive by construction.

    A `match` with no default arm is deliberate: adding a sixth stage output without a
    branch here is a mypy error, not a runtime surprise in the worker.
    """
    match output:
        case Page():
            return PageRow(
                id=output.id,
                guide_id=output.guide_id,
                ordinal=output.ordinal,
                width_px=output.width_px,
                height_px=output.height_px,
                image_blob_key=output.image_blob_key,
            )
        case Region():
            return RegionRow(
                id=output.id,
                page_id=output.page_id,
                kind=output.kind,
                x0=output.bbox.x0,
                y0=output.bbox.y0,
                x1=output.bbox.x1,
                y1=output.bbox.y1,
            )
        case Step():
            return StepRow(
                id=output.id,
                guide_id=output.guide_id,
                ordinal=output.ordinal,
                instruction_text=output.instruction_text,
                region_ids=list(output.region_ids),
            )
        case Part():
            return PartRow(
                id=output.id,
                guide_id=output.guide_id,
                name=output.name,
                quantity=output.quantity,
                identifier=output.identifier,
            )


def _row_to_page(row: PageRow) -> Page:
    return Page(
        id=row.id,
        guide_id=row.guide_id,
        ordinal=row.ordinal,
        width_px=row.width_px,
        height_px=row.height_px,
        image_blob_key=row.image_blob_key,
    )


def _row_to_region(row: RegionRow) -> Region:
    return Region(
        id=row.id,
        page_id=row.page_id,
        kind=row.kind,
        bbox=BBox(x0=row.x0, y0=row.y0, x1=row.x1, y1=row.y1),
    )


def _row_to_step(row: StepRow) -> Step:
    return Step(
        id=row.id,
        guide_id=row.guide_id,
        ordinal=row.ordinal,
        instruction_text=row.instruction_text,
        region_ids=list(row.region_ids),
    )


def _row_to_part(row: PartRow) -> Part:
    return Part(
        id=row.id,
        guide_id=row.guide_id,
        name=row.name,
        quantity=row.quantity,
        identifier=row.identifier,
    )


def _delete_for(stage: GuideStatus, guide_id: uuid.UUID) -> list[Delete]:
    """Statements that remove exactly `stage`'s output for exactly `guide_id` (AC4).

    `regions` is scoped through its page because a `Region` carries `page_id` and not
    `guide_id` (domain/region.py). The subquery is the scoping: a bare
    `DELETE FROM regions` would take every guide's layout with it.
    """
    statements: list[Delete] = []
    for row_type in STAGE_OUTPUT_ROWS[stage]:
        if row_type is RegionRow:
            statements.append(
                delete(RegionRow).where(
                    RegionRow.page_id.in_(select(PageRow.id).where(PageRow.guide_id == guide_id))
                )
            )
        else:
            statements.append(delete(row_type).where(row_type.guide_id == guide_id))  # type: ignore[attr-defined]
    return statements


class GuideRepository:
    """Reads and writes the aggregate root. AC3's four methods, and no query builder."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, guide: Guide) -> Guide:
        """Insert `guide` and return it, flushed but not committed.

        Flushed so a unique-slug collision surfaces here rather than at the caller's
        commit, where it is far from the statement that caused it. Not committed, because
        the caller owns the transaction (D-015.5).
        """
        self._session.add(_guide_to_row(guide))
        await self._session.flush()
        return guide

    async def get(self, guide_id: uuid.UUID) -> Guide | None:
        """The guide, or `None` if there is none. Absence is a value (D-014.4)."""
        result = await self._session.execute(select(GuideRow).where(GuideRow.id == guide_id))
        row = result.scalars().one_or_none()
        return None if row is None else _row_to_guide(row)

    async def set_status(
        self, guide_id: uuid.UUID, status: GuideStatus, *, last_error: str | None = None
    ) -> Guide:
        """Move the guide to `status`, stamping `updated_at`.

        `last_error` is written unconditionally, so a successful transition clears the
        error a previous failure left behind. Leaving a stale error on a guide that has
        since recovered is how a review UI reports a problem that no longer exists.

        The timestamp comes from `stepkit_core.clock`, never from the database: a
        DB-side `now()` would differ from the value a retried transaction already
        carried, and `Guide.updated_at` is documented as store-managed for exactly this
        reason (domain/guide.py).
        """
        result = await self._session.execute(select(GuideRow).where(GuideRow.id == guide_id))
        row = result.scalars().one_or_none()
        if row is None:
            raise GuideNotFoundError(str(guide_id))
        row.status = status
        row.last_error = last_error
        row.updated_at = utc_now()
        await self._session.flush()
        return _row_to_guide(row)

    async def list_by_status(
        self, status: GuideStatus, *, limit: int = DEFAULT_LIST_LIMIT
    ) -> list[Guide]:
        """Guides in `status`, oldest first, bounded."""
        result = await self._session.execute(
            select(GuideRow)
            .where(GuideRow.status == status)
            .order_by(GuideRow.created_at, GuideRow.id)
            .limit(limit)
        )
        return [_row_to_guide(row) for row in result.scalars()]


class StageOutputRepository:
    """The D-007 half of persistence: one stage's rows, replaced wholesale."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def replace(
        self, guide_id: uuid.UUID, stage: GuideStatus, rows: Sequence[StageOutput]
    ) -> None:
        """Replace everything `stage` wrote for `guide_id` with `rows` (AC4, D-007).

        Delete and insert share the caller's transaction, so a stage that raises midway
        leaves the previous output intact. A separate transaction for the delete would
        leave a guide missing a stage with nothing queued to rewrite it.

        Raises `ValueError` for a stage that owns no rows and `TypeError` for a row the
        stage does not produce. Both would otherwise be silent: the first deletes nothing
        and inserts nothing, the second deletes the real output and then fails to insert.
        """
        expected = _STAGE_OUTPUT_TYPE.get(stage)
        if expected is None:
            raise ValueError(
                f"{stage} is not a row-producing stage; "
                f"expected one of {sorted(s.value for s in _STAGE_OUTPUT_TYPE)}"
            )
        wrong = sorted({type(row).__name__ for row in rows if not isinstance(row, expected)})
        if wrong:
            raise TypeError(f"{stage} produces {expected.__name__}, not {', '.join(wrong)}")

        for statement in _delete_for(stage, guide_id):
            await self._session.execute(statement)
        if stage is GuideStatus.ENRICHED:
            # ENRICHED's output is split (P0-06 AC4a, D-017): it writes `parts` rows *and*
            # `steps.instruction_text`, and steps belong to SEGMENTED, so deleting
            # `STAGE_OUTPUT_ROWS[ENRICHED]` only replaces half of what this stage wrote.
            # The reset lives here rather than in the runner because this method's whole
            # contract is "everything `stage` wrote"; a second caller -- P0-09, a backfill
            # script -- would otherwise skip it and silently produce a guide that is half
            # one enrichment run and half another.
            await self.clear_instruction_text(guide_id)
        self._session.add_all([_output_to_row(row) for row in rows])
        await self._session.flush()

    async def clear_instruction_text(self, guide_id: uuid.UUID) -> None:
        """Return every step of `guide_id` to "no enricher has run" (D-014.4).

        `None` rather than `""`: the domain distinguishes "not enriched" from "enriched to
        nothing", and collapsing them would make an un-rerun guide indistinguishable from
        a broken model (`domain/step.py`). A narrow UPDATE and not a delete-and-reinsert,
        because the step rows themselves are SEGMENTED's output and re-running ENRICHED
        must touch nothing upstream (D-007).
        """
        await self._session.execute(
            update(StepRow).where(StepRow.guide_id == guide_id).values(instruction_text=None)
        )
        await self._session.flush()

    async def list_pages(self, guide_id: uuid.UUID) -> list[Page]:
        result = await self._session.execute(
            select(PageRow).where(PageRow.guide_id == guide_id).order_by(PageRow.ordinal)
        )
        return [_row_to_page(row) for row in result.scalars()]

    async def list_regions(self, guide_id: uuid.UUID) -> list[Region]:
        """Regions belong to pages, so the guide scope is a join (domain/region.py)."""
        result = await self._session.execute(
            select(RegionRow)
            .join(PageRow, RegionRow.page_id == PageRow.id)
            .where(PageRow.guide_id == guide_id)
            .order_by(PageRow.ordinal, RegionRow.id)
        )
        return [_row_to_region(row) for row in result.scalars()]

    async def list_steps(self, guide_id: uuid.UUID) -> list[Step]:
        result = await self._session.execute(
            select(StepRow).where(StepRow.guide_id == guide_id).order_by(StepRow.ordinal)
        )
        return [_row_to_step(row) for row in result.scalars()]

    async def list_parts(self, guide_id: uuid.UUID) -> list[Part]:
        result = await self._session.execute(
            select(PartRow).where(PartRow.guide_id == guide_id).order_by(PartRow.id)
        )
        return [_row_to_part(row) for row in result.scalars()]
