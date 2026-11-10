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

**Idempotence (D-007, D-018).** `StageOutputRepository.replace` takes the whole
`StageOutput` -- the rows a stage creates *and* the fields it writes onto rows an earlier
stage made -- and deletes, resets, inserts and patches on one session, so no half of it
can outlive a failure in another. The deletion scope is declared as data in
`models.STAGE_OUTPUT_ROWS`; the reset scope is read off the patches themselves, so no
caller branches on `GuideStatus` to write a split output correctly.

**A re-run invalidates what follows it (D-019).** `regions.page_id` is `ON DELETE
CASCADE`, so replacing RASTERIZED's pages takes LAID_OUT's regions with them. That is
intended, not an accident of the schema: no page identity survives a re-rasterization, so
a region kept across one would point at an image that has changed. The runner re-enqueues
the successor, and the guide rebuilds.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, cast

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    Delete,
    Table,
    delete,
    func,
    literal,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_core.clock import utc_now
from stepkit_core.domain import (
    BBox,
    Guide,
    GuideDocument,
    GuideStatus,
    GuideVersion,
    Page,
    Part,
    Region,
    Step,
)
from stepkit_core.store.models import (
    STAGE_OUTPUT_ROWS,
    Base,
    GuideRow,
    GuideVersionRow,
    PageRow,
    PartRow,
    RegionRow,
    StepRow,
)

__all__ = [
    "GuideNotFoundError",
    "GuideRepository",
    "GuideVersionRepository",
    "RowPatch",
    "StageOutput",
    "StageOutputRepository",
    "StageRow",
]

#: A row a stage creates in a table it owns.
type StageRow = Page | Region | Step | Part


@dataclass(frozen=True)
class RowPatch:
    """One field write onto a row an earlier stage created (D-018).

    `target` names the domain type, not the table: the stage vocabulary is domain models
    everywhere else on this boundary, and the table is derived here from `_PATCH_ROW`.
    `fields` is restricted to nullable columns, because `replace` resets every field its
    patches name before applying them -- a non-nullable column has no "no stage has
    written this yet" value to reset *to* (D-014.4), so patching one would make the reset
    either a lie or an IntegrityError.
    """

    target: type[StageRow]
    row_id: uuid.UUID
    fields: Mapping[str, Any]


@dataclass(frozen=True)
class StageOutput:
    """Everything one stage writes: new rows, and fields on rows earlier stages made.

    Both default empty, so a stage whose whole output is new rows in one table reads as
    it always did. The shape carries the meaning (D-018): empty `rows` with non-empty
    `patches` is an enrichment by construction, so nothing below has to branch on
    `GuideStatus` to write it correctly.
    """

    rows: Sequence[StageRow] = ()
    patches: Sequence[RowPatch] = field(default_factory=tuple)


# Which domain type each row-producing stage emits. Paired with `STAGE_OUTPUT_ROWS` in
# `models.py`: that one says what to delete, this one says what may be inserted. A stage
# missing from either mapping is rejected rather than silently writing nothing.
#
# `MappingProxyType` for B-012's reason (M1 S1): a `Final[Mapping]` annotation is a note
# to the type checker, and a plain dict behind it is process-wide mutable state.
_STAGE_OUTPUT_TYPE: Final[Mapping[GuideStatus, type[StageRow]]] = MappingProxyType(
    {
        GuideStatus.RASTERIZED: Page,
        GuideStatus.LAID_OUT: Region,
        GuideStatus.SEGMENTED: Step,
        GuideStatus.ENRICHED: Part,
    }
)

#: The row class behind each patchable domain type. Separate from `_STAGE_OUTPUT_TYPE`
#: because a patch names the type it *writes onto*, which is some earlier stage's output.
_PATCH_ROW: Final[Mapping[type[StageRow], type[Base]]] = MappingProxyType(
    {Page: PageRow, Region: RegionRow, Step: StepRow, Part: PartRow}
)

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


def _output_to_row(output: StageRow) -> Base:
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


def _row_to_version(row: GuideVersionRow) -> GuideVersion:
    """Validate the stored payload on the way out rather than trusting the column.

    The JSONB went in through `GuideDocument` and comes back through it, so a payload
    written by anything else -- a migration, a psql session, a future admin tool -- is
    rejected here instead of reaching a player as a half-shaped object.
    """
    return GuideVersion(
        id=row.id,
        guide_id=row.guide_id,
        version_number=row.version_number,
        published_at=row.published_at,
        document=GuideDocument.model_validate(row.document),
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


def _scope_to_guide(row_type: type[Base], guide_id: uuid.UUID) -> ColumnElement[bool]:
    """The predicate that confines a statement on `row_type` to one guide.

    `regions` is scoped through its page because a `Region` carries `page_id` and not
    `guide_id` (domain/region.py). The subquery is the scoping: a bare
    `DELETE FROM regions` would take every guide's layout with it. Shared by the delete
    half of `replace` and by the patch reset, so the two cannot drift apart -- a reset
    that forgot the scope would null a column across every guide in the database.
    """
    if row_type is RegionRow:
        return RegionRow.page_id.in_(select(PageRow.id).where(PageRow.guide_id == guide_id))
    return row_type.guide_id == guide_id  # type: ignore[attr-defined,no-any-return]


def _delete_for(stage: GuideStatus, guide_id: uuid.UUID) -> list[Delete]:
    """Statements that remove exactly `stage`'s own rows for exactly `guide_id` (AC4).

    "Own rows" and not "everything the stage wrote": fields it patched onto an earlier
    stage's rows are reset separately, from the patches themselves (D-018).

    **The delete cascades downstream, and that is intended (D-019).** `regions.page_id`
    is `ON DELETE CASCADE`, so deleting RASTERIZED's pages takes LAID_OUT's regions with
    them. Preserving them was rejected: there is no page identity stable across two
    rasterization runs, so a surviving region would describe an image that has changed.
    The runner re-enqueues the successor so the guide rebuilds.
    """
    return [
        delete(row_type).where(_scope_to_guide(row_type, guide_id))
        for row_type in STAGE_OUTPUT_ROWS[stage]
    ]


def _patch_target(patch: RowPatch) -> type[Base]:
    """The row class a patch writes onto, with its field names checked against it.

    Both failures are rejected here rather than at the UPDATE, because both are silent
    there: an unknown column raises far from the stage that named it, and a non-nullable
    one makes the reset step in `replace` impossible to perform honestly.
    """
    row_type = _PATCH_ROW.get(patch.target)
    if row_type is None:
        raise ValueError(
            f"{patch.target.__name__} is not a patchable output type; "
            f"expected one of {sorted(t.__name__ for t in _PATCH_ROW)}"
        )
    columns = cast("Table", row_type.__table__).columns
    for name in patch.fields:
        if name not in columns:
            raise ValueError(f"{patch.target.__name__} has no field {name!r} to patch")
        if not columns[name].nullable:
            raise ValueError(
                f"{patch.target.__name__}.{name} is not nullable, so a re-run could not "
                "reset it; a patch must target a field that has an absent value (D-014.4)"
            )
    return row_type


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

    async def get_by_slug(self, public_slug: str) -> Guide | None:
        """The guide a public slug names, or `None`. What `/player/{slug}` resolves through.

        A separate method and not a `list_by(...)` filter, because the column carries a
        unique index: one row or none is the only answer there is, and a method returning
        a list would invite a caller to handle a second one that cannot exist.
        """
        result = await self._session.execute(
            select(GuideRow).where(GuideRow.public_slug == public_slug)
        )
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


class GuideVersionRepository:
    """Mints and reads immutable published snapshots (P0-09 AC5/AC6, PLAN.md 2.4 step 8).

    **A version is written once and read forever.** There is no update method and no
    delete, because the whole point of the row is that an already-printed QR code keeps
    resolving to the same bytes. `GuideVersion` is frozen in the domain; the absence of a
    writer here is the other half of that guarantee.

    **The payload is stored, not recomputed.** `publish` writes the whole
    `GuideDocument` into `guide_versions.document`, and `latest` reads it back out of
    that column. Assembling it from live `Step` rows at read time would be smaller code
    and would mean a D-007 re-run of SEGMENTED silently changed what an existing version
    resolves to -- the one failure versioning exists to prevent (D-014.5).

    Publishing does **not** move the guide's status. `PUBLISHED` is terminal in the
    transition table (D-017.1) and re-publishing mints a version rather than advancing a
    state machine, so a guide stays at `DRAFTED` and can be re-drafted afterwards.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def publish(self, guide_id: uuid.UUID, document: GuideDocument) -> GuideVersion:
        """Mint the next version of `guide_id` carrying `document`.

        The number is `max + 1` for this guide, read in the caller's transaction. The
        unique constraint on `(guide_id, version_number)` is what makes that safe rather
        than a read-modify-write race: two concurrent publishes do not silently produce
        two version 2s, one of them raises.

        Flushed, not committed: the caller owns the transaction (D-015.5).
        """
        highest = (
            await self._session.execute(
                select(func.max(GuideVersionRow.version_number)).where(
                    GuideVersionRow.guide_id == guide_id
                )
            )
        ).scalar_one_or_none()
        version = GuideVersion(
            guide_id=guide_id,
            version_number=(highest or 0) + 1,
            document=document,
        )
        self._session.add(
            GuideVersionRow(
                id=version.id,
                guide_id=version.guide_id,
                version_number=version.version_number,
                published_at=version.published_at,
                # `mode="json"` so what lands in JSONB is the same rendering the player
                # parses: UUIDs as strings, datetimes as ISO-8601. A Python-mode dump
                # would put `uuid.UUID` objects in front of the JSON serializer and the
                # column would hold a different shape than the document's own schema.
                document=document.model_dump(mode="json"),
            )
        )
        await self._session.flush()
        return version

    async def latest(self, guide_id: uuid.UUID) -> GuideVersion | None:
        """The highest-numbered version of `guide_id`, or `None`. What `/g/{slug}` resolves to."""
        result = await self._session.execute(
            select(GuideVersionRow)
            .where(GuideVersionRow.guide_id == guide_id)
            .order_by(GuideVersionRow.version_number.desc())
            .limit(1)
        )
        row = result.scalars().one_or_none()
        return None if row is None else _row_to_version(row)

    async def get(self, guide_id: uuid.UUID, version_number: int) -> GuideVersion | None:
        """One specific version. What `/g/{slug}/v/{n}` resolves to (PLAN.md Phase 3)."""
        result = await self._session.execute(
            select(GuideVersionRow).where(
                GuideVersionRow.guide_id == guide_id,
                GuideVersionRow.version_number == version_number,
            )
        )
        row = result.scalars().one_or_none()
        return None if row is None else _row_to_version(row)


class StageOutputRepository:
    """The D-007 half of persistence: one stage's rows, replaced wholesale."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def replace(self, guide_id: uuid.UUID, stage: GuideStatus, output: StageOutput) -> None:
        """Replace everything `stage` wrote for `guide_id` with `output` (AC4, D-007, D-018).

        Four statements, one transaction, in this order:

        1. delete the rows `stage` owns;
        2. reset every field `output.patches` targets, across this guide, to `None`;
        3. insert `output.rows`;
        4. apply the patches.

        Step 2 is what makes a stage with a split output idempotent. ENRICHED writes
        `parts` rows *and* `steps.instruction_text`, and the steps belong to SEGMENTED, so
        deleting `STAGE_OUTPUT_ROWS[ENRICHED]` replaces only half of what the stage wrote.
        It is driven by the patches rather than by a branch on `GuideStatus` (which is how
        this was first written, and why ENRICHED could never succeed -- the reset ran
        *after* the enricher's own write, M1 C1): a stage that patches nothing resets
        nothing, and a future stage that patches something else is covered unchanged.

        Raises `ValueError` for a stage that owns no rows, for a patch that names a field
        the row has not got or cannot reset, and for a patch that matches no row; and
        `TypeError` for a row the stage does not produce. Each would otherwise be silent:
        the first deletes nothing and inserts nothing, and the last writes nothing while
        the stage reports success.
        """
        expected = _STAGE_OUTPUT_TYPE.get(stage)
        if expected is None:
            raise ValueError(
                f"{stage} is not a row-producing stage; "
                f"expected one of {sorted(s.value for s in _STAGE_OUTPUT_TYPE)}"
            )
        wrong = sorted({type(row).__name__ for row in output.rows if not isinstance(row, expected)})
        if wrong:
            raise TypeError(f"{stage} produces {expected.__name__}, not {', '.join(wrong)}")
        targets = [_patch_target(patch) for patch in output.patches]

        for statement in _delete_for(stage, guide_id):
            await self._session.execute(statement)
        await self._reset_patched_fields(guide_id, output.patches, targets)
        self._session.add_all([_output_to_row(row) for row in output.rows])
        await self._session.flush()
        for patch, row_type in zip(output.patches, targets, strict=True):
            await self._apply_patch(guide_id, patch, row_type)
        await self._session.flush()

    async def _reset_patched_fields(
        self,
        guide_id: uuid.UUID,
        patches: Sequence[RowPatch],
        targets: Sequence[type[Base]],
    ) -> None:
        """Return every field the patches name to "no stage has written this" (D-014.4).

        Guide-wide, not patch-wide: a re-run that patches fewer rows than the last one
        must not leave the last run's values on the rows it no longer touches. That is
        the whole hazard -- half of one run beside half of another, with nothing to
        notice it. `None` rather than `""`, because the domain distinguishes "not
        enriched" from "enriched to nothing" (`domain/step.py`).

        A narrow UPDATE and not a delete-and-reinsert: the rows themselves belong to an
        earlier stage, and re-running this one must not touch upstream output (D-007).
        """
        fields = {
            (row_type, name)
            for patch, row_type in zip(patches, targets, strict=True)
            for name in patch.fields
        }
        for row_type, name in sorted(fields, key=lambda pair: (pair[0].__name__, pair[1])):
            await self._session.execute(
                update(row_type).where(_scope_to_guide(row_type, guide_id)).values({name: None})
            )
        if fields:
            await self._session.flush()

    async def _apply_patch(
        self, guide_id: uuid.UUID, patch: RowPatch, row_type: type[Base]
    ) -> None:
        """Write one patch, scoped to the guide as well as to the row id.

        The guide scope is not redundant with the primary key: it is what stops a stage
        that computed an id from another guide's output writing across the boundary every
        other statement here respects. A patch matching no row raises, because a stage
        whose enrichment landed nowhere must not report success (B-009's rule: the
        failure has to be observable).
        """
        statement = (
            update(row_type)
            .where(row_type.id == patch.row_id, _scope_to_guide(row_type, guide_id))  # type: ignore[attr-defined]
            .values(dict(patch.fields))
        )
        result = cast("CursorResult[Any]", await self._session.execute(statement))
        if result.rowcount == 0:
            raise ValueError(
                f"patch for {patch.target.__name__} {patch.row_id} matched no row of "
                f"guide {guide_id}"
            )

    async def list_pages(self, guide_id: uuid.UUID) -> list[Page]:
        result = await self._session.execute(
            select(PageRow).where(PageRow.guide_id == guide_id).order_by(PageRow.ordinal)
        )
        return [_row_to_page(row) for row in result.scalars()]

    async def page_image_is_referenced(self, image_blob_key: str) -> bool:
        """Whether any page in any guide names this blob as its image.

        The question `GET /blobs/{key}` has to answer before it serves anything.
        It is deliberately *not* scoped to a guide: the key is already a content
        address, two guides built from the same manual share one, and the route has
        no guide to scope by -- a document's `image_urls` carry the digest alone
        (D-023.5 keeps blob keys out of the published payload entirely, so there is
        no slug on the address a browser fetches).

        What it buys is the property the route could not state before: a digest
        that is not some page's image is unservable **by construction**, which
        makes `guides.source_blob_key` -- the stranger's uploaded PDF, in the same
        store under its own digest -- unreachable rather than merely unguessable.

        `select 1 ... limit 1` and not a count: the answer is a boolean and the
        index (`ix_pages_image_blob_key`) can satisfy it without touching a row.

        **Total for any `str`, because the caller's argument is a URL path segment.**
        `/blobs/{key}` passes whatever a stranger typed, and a NUL byte is the one
        character Postgres `text` cannot hold -- asyncpg raises on the *parameter*,
        before any statement runs, which turned a malformed key into a 500 and made it
        tellable from the 404 every other refusal on that route gets (D-032.2). The
        answer is not a guess: the `image_blob_key_is_a_digest` CHECK on `pages` means
        no stored key contains one, so "no page names this" is exactly right. **Not** a
        second spelling of the sha-256 charset rule -- that stays in
        `LocalBlobStore._path` and has its own probe -- it is the one byte the driver
        cannot carry.
        """
        if "\x00" in image_blob_key:
            return False
        result = await self._session.execute(
            select(literal(1)).where(PageRow.image_blob_key == image_blob_key).limit(1)
        )
        return result.scalar_one_or_none() is not None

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
