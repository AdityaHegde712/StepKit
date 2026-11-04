"""The store against a real Postgres (P0-04 AC2, AC3, AC4, AC5, AC6).

Everything here needs the database to be Postgres specifically. The CHECK constraints are
POSIX-regex, the pending-job index is partial, `region_ids` is an array column, and the
migration is written in the PostgreSQL dialect. SQLite would not merely be a weaker
oracle, it would answer different questions -- which is why AC5 forbids it and why the
container fixture raises rather than skips.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import CheckConstraint, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from stepkit_core.domain import (
    BLOB_KEY_PATTERN,
    BBox,
    Guide,
    GuideStatus,
    Page,
    Part,
    Region,
    RegionKind,
    Step,
)
from stepkit_core.ports import JobState
from stepkit_core.store.models import STAGE_OUTPUT_ROWS, Base, GuideVersionRow, JobRow
from stepkit_core.store.queue import PostgresJobQueue
from stepkit_core.store.repositories import (
    GuideNotFoundError,
    GuideRepository,
    RowPatch,
    StageOutput,
    StageOutputRepository,
)

pytestmark = pytest.mark.integration

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
EXPECTED_TABLES = {"guides", "guide_versions", "pages", "regions", "steps", "parts", "jobs"}


def _guide(slug: str = "guide001", status: GuideStatus = GuideStatus.RECEIVED) -> Guide:
    return Guide(
        source_filename="manual.pdf",
        source_blob_key=DIGEST_A,
        public_slug=slug,
        status=status,
    )


def _page(guide_id: uuid.UUID, ordinal: int = 1) -> Page:
    return Page(
        guide_id=guide_id,
        ordinal=ordinal,
        width_px=1654,
        height_px=2339,
        image_blob_key=DIGEST_B,
    )


def _region(page_id: uuid.UUID) -> Region:
    return Region(
        page_id=page_id,
        kind=RegionKind.DIAGRAM,
        bbox=BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0),
    )


def _step(guide_id: uuid.UUID, ordinal: int, region_ids: Sequence[uuid.UUID] = ()) -> Step:
    return Step(guide_id=guide_id, ordinal=ordinal, region_ids=list(region_ids))


def _part(guide_id: uuid.UUID, name: str = "15mm cam lock") -> Part:
    return Part(guide_id=guide_id, name=name, quantity=8)


def _assert_is_domain_only(value: Any, path: str = "return") -> None:
    """Recursive runtime half of the AC3 boundary claim.

    The static check in `test_store_boundary.py` reads annotations; an annotation can
    lie. This reads the object actually handed back, and recurses, because a
    `list[Guide]` containing one ORM row is the shape a partial conversion produces.
    """
    module_root = type(value).__module__.split(".")[0]
    assert module_root != "sqlalchemy", f"{path} is a SQLAlchemy object: {type(value)!r}"
    assert not isinstance(value, Base), f"{path} is a declarative ORM row: {type(value)!r}"
    if isinstance(value, list | tuple | set):
        for index, item in enumerate(value):
            _assert_is_domain_only(item, f"{path}[{index}]")


# --------------------------------------------------------------------------- AC2


def test_migration_applies_to_an_empty_database_and_downgrades_cleanly(
    empty_database_dsn: str,
    alembic_runner: Any,
    table_names_reader: Any,
) -> None:
    """AC2, both directions. The downgrade is the half that gets exercised at 2am."""
    before = table_names_reader(empty_database_dsn)
    assert before == set(), f"fixture database was not empty: {before}"

    alembic_runner(empty_database_dsn, "upgrade", "head")
    after_upgrade = table_names_reader(empty_database_dsn)
    assert after_upgrade == EXPECTED_TABLES | {"alembic_version"}

    alembic_runner(empty_database_dsn, "downgrade", "base")
    after_downgrade = table_names_reader(empty_database_dsn)
    assert after_downgrade == {"alembic_version"}, (
        f"downgrade left tables behind: {sorted(after_downgrade - {'alembic_version'})}"
    )


async def test_migrated_schema_matches_the_declarative_models(engine: AsyncEngine) -> None:
    """A migration that has drifted from the models is a migration nobody can trust.

    The repository tests run against the migrated schema, so without this the models could
    declare a column the database does not have and only P0-10 would find out.

    **What `compare_metadata` cannot see, and therefore what this test does not claim.**
    Alembic's autogenerate comparison covers tables, columns, types, nullability, indexes
    and unique constraints. It does **not** compare CHECK constraints at all. Every CHECK
    in M1 is invisible here: the two blob-key digest patterns, the slug charset, the four
    enum CHECKs, the bbox bounds, `quantity > 0` and `attempts >= 0`. D-016's consequence
    note named this test as the whole mitigation for "constraints are stated twice and can
    drift"; it is only half of it. The CHECK half is
    `test_every_check_constraint_in_the_live_database_matches_the_models` below, and the
    narrower blob-key probe beside it. M1 review finding C3.
    """

    def _diff(connection: Any) -> list[Any]:
        context = MigrationContext.configure(connection)
        return list(compare_metadata(context, Base.metadata))

    async with engine.connect() as connection:
        differences = await connection.run_sync(_diff)
    assert differences == [], f"models and migration disagree: {differences}"


# The CHECK half of the same question. `compare_metadata` above is blind to it (C3), so
# these two read the constraints out of the running server instead.

MIRROR_SCHEMA = "models_mirror"

CHECK_CONSTRAINTS_SQL = text("""
    SELECT rel.relname  AS table_name,
           con.conname  AS constraint_name,
           pg_get_constraintdef(con.oid) AS definition
    FROM pg_constraint AS con
    JOIN pg_class      AS rel ON rel.oid = con.conrelid
    JOIN pg_namespace  AS ns  ON ns.oid = rel.relnamespace
    WHERE con.contype = 'c' AND ns.nspname = :schema
""")


async def _live_check_constraints(
    connection: AsyncConnection, schema: str
) -> dict[tuple[str, str], str]:
    """Every CHECK in one schema, as the server itself renders it."""
    result = await connection.execute(CHECK_CONSTRAINTS_SQL, {"schema": schema})
    return {(row.table_name, row.constraint_name): row.definition for row in result}


def _declared_check_constraint_names() -> set[tuple[str, str]]:
    # `Constraint.name` is typed as `str | _NoneName | None`; the `str` test both
    # narrows it and drops any constraint SQLAlchemy left unnamed, which cannot be
    # compared by name and which `test_metadata_has_a_naming_convention` already forbids.
    return {
        (table.name, constraint.name)
        for table in Base.metadata.tables.values()
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint) and isinstance(constraint.name, str)
    }


async def test_every_check_constraint_in_the_live_database_matches_the_models(
    engine: AsyncEngine,
) -> None:
    """D-016.2's constraints, compared where they actually live. M1 review finding C3.

    `test_migrated_schema_matches_the_declarative_models` cannot do this: alembic's
    `compare_metadata` does not look at CHECK constraints, so `models.py` could
    interpolate one pattern while `0001_initial.py` hard-codes another and nothing in the
    suite would redden. `BLOB_KEY_PATTERN` is the live example -- interpolated in the
    models, spelled out in the migration, and the column it guards is a path-traversal
    boundary (D-015.4).

    **How the two sides are made comparable, and what that erases.** Postgres does not
    store clause text; it stores a parse tree and re-renders it, adding casts
    (`(public_slug)::text`), parentheses and spacing that no author wrote. Normalising
    that by hand -- stripping `::text`, collapsing parens -- is how a comparison quietly
    stops being able to fail, which is B-009's defect class and the reason C3 exists.

    So nothing here is normalised. The models' DDL is executed into a scratch schema on
    the same server, inside a transaction that is always rolled back, and **both** sides
    are then read back through `pg_get_constraintdef`. The same parser and the same
    deparser see both, so any textual difference is a real difference in the clause.

    What the comparison does erase, stated plainly:

    * **The schema name.** Constraints are keyed by `(table, constraint name)`, so
      `models_mirror.guides` and `public.guides` compare as the same table. Nothing else
      about either side is rewritten or dropped.
    * **Nothing about the clause itself.** Not casts, not spacing, not parenthesisation,
      not the regex literal, not the enum value list. `'^[0-9a-f]{64}$'` and
      `'^[0-9a-fA-F]{64}$'` are different strings and compare unequal, which is the whole
      point.

    The residual weakness runs the safe way: this compares *text*, not meaning, so two
    clauses that are logically equal but written differently (`quantity > 0` against
    `0 < quantity`) would fail. That is a false red, which a reader fixes; it is not a
    false green, which a reader never sees.
    """
    declared = _declared_check_constraint_names()
    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{MIRROR_SCHEMA}" CASCADE'))
            await connection.execute(text(f'CREATE SCHEMA "{MIRROR_SCHEMA}"'))
            # Only the mirror, so `create_all` cannot see the migrated tables in `public`
            # and decide there is nothing to create. LOCAL so the setting dies with the
            # transaction rather than riding a pooled connection into the next test.
            await connection.execute(text(f'SET LOCAL search_path TO "{MIRROR_SCHEMA}"'))
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, checkfirst=False))
            migrated = await _live_check_constraints(connection, "public")
            from_models = await _live_check_constraints(connection, MIRROR_SCHEMA)
        finally:
            # The rollback is the cleanup: DDL is transactional in Postgres, so the
            # scratch schema never exists for anyone else, on success or on failure.
            await transaction.rollback()

    # Non-vacuity, first. Two empty reads would compare equal and prove nothing, and a
    # CHECK that the migration never created is the drift this test exists to catch.
    assert set(migrated) == declared, (
        "the migrated schema does not hold exactly the CHECK constraints the models "
        f"declare; missing: {sorted(declared - set(migrated))}, "
        f"unexpected: {sorted(set(migrated) - declared)}"
    )

    disagreeing = {
        key: (migrated[key], from_models.get(key))
        for key in sorted(migrated)
        if migrated.get(key) != from_models.get(key)
    }
    assert not disagreeing, (
        "the migration and the models declare different CHECK clauses "
        f"(migrated, models): {disagreeing}"
    )


async def test_the_live_database_enforces_the_domains_blob_key_pattern(
    engine: AsyncEngine,
) -> None:
    """D-015.4, read off the server rather than off the metadata.

    `test_store_schema.py::test_durable_constrained_string_is_bounded_and_checked` asserts
    the same thing against `Base.metadata`, which is the side that imports the pattern --
    it cannot fail when the migration is what holds the stale spelling. Postgres keeps a
    string literal verbatim inside the deparsed clause, so this needs no normalisation at
    all: the domain's pattern is either in the live constraint or it is not.
    """
    async with engine.connect() as connection:
        migrated = await _live_check_constraints(connection, "public")

    digest_constraints = {
        ("guides", "ck_guides_source_blob_key_is_a_digest"),
        ("pages", "ck_pages_image_blob_key_is_a_digest"),
    }
    missing = digest_constraints - set(migrated)
    assert not missing, f"the live schema has no digest CHECK for: {sorted(missing)}"

    stale = {
        key: migrated[key] for key in digest_constraints if BLOB_KEY_PATTERN not in migrated[key]
    }
    assert not stale, (
        f"the live database does not enforce the domain's BLOB_KEY_PATTERN {BLOB_KEY_PATTERN!r}; "
        f"it is still enforcing: {stale}"
    )


# --------------------------------------------------------------------------- AC3


async def test_guide_round_trips_through_create_and_get(session: AsyncSession) -> None:
    guide = _guide()
    async with session.begin():
        created = await GuideRepository(session).create(guide)
    async with session.begin():
        fetched = await GuideRepository(session).get(guide.id)

    assert created == guide
    assert fetched == guide


async def test_get_returns_none_for_an_unknown_guide(session: AsyncSession) -> None:
    """D-014.4: absence is `None`, not an exception and not a half-built Guide."""
    async with session.begin():
        assert await GuideRepository(session).get(uuid.uuid4()) is None


async def test_set_status_writes_the_status_and_stamps_updated_at(session: AsyncSession) -> None:
    """`Guide.updated_at` is store-managed by design (domain/guide.py)."""
    guide = _guide()
    repository = GuideRepository(session)
    async with session.begin():
        await repository.create(guide)
    async with session.begin():
        updated = await repository.set_status(guide.id, GuideStatus.RASTERIZED)

    assert updated.status is GuideStatus.RASTERIZED
    assert updated.updated_at > guide.updated_at
    assert updated.created_at == guide.created_at


async def test_set_status_records_and_then_clears_last_error(session: AsyncSession) -> None:
    """P0-06 AC4 writes the error with the status; the next success must not leave it behind."""
    guide = _guide()
    repository = GuideRepository(session)
    async with session.begin():
        await repository.create(guide)
    async with session.begin():
        failed = await repository.set_status(guide.id, GuideStatus.FAILED, last_error="boom")
    async with session.begin():
        recovered = await repository.set_status(guide.id, GuideStatus.RASTERIZED)

    assert failed.last_error == "boom"
    assert recovered.last_error is None


async def test_set_status_on_an_unknown_guide_raises_a_domain_error(session: AsyncSession) -> None:
    with pytest.raises(GuideNotFoundError):
        async with session.begin():
            await GuideRepository(session).set_status(uuid.uuid4(), GuideStatus.RASTERIZED)


async def test_list_by_status_returns_only_matching_guides(session: AsyncSession) -> None:
    repository = GuideRepository(session)
    async with session.begin():
        await repository.create(_guide("guide001", GuideStatus.RECEIVED))
        await repository.create(_guide("guide002", GuideStatus.RECEIVED))
        await repository.create(_guide("guide003", GuideStatus.DRAFTED))
    async with session.begin():
        received = await repository.list_by_status(GuideStatus.RECEIVED)

    assert {guide.public_slug for guide in received} == {"guide001", "guide002"}


async def test_no_repository_call_returns_a_sqlalchemy_object(session: AsyncSession) -> None:
    """AC3, runtime half. Derived from the claim, not from how the conversion is written."""
    guide = _guide()
    guides = GuideRepository(session)
    stage_output = StageOutputRepository(session)
    page = _page(guide.id)

    async with session.begin():
        created = await guides.create(guide)
        # `replace` is the one public method that returns nothing, so it is exercised
        # here for its side effect and excluded from the value check below.
        await stage_output.replace(guide.id, GuideStatus.RASTERIZED, StageOutput(rows=[page]))
        results = [
            created,
            await guides.get(guide.id),
            await guides.set_status(guide.id, GuideStatus.RASTERIZED),
            await guides.list_by_status(GuideStatus.RASTERIZED),
            await stage_output.list_pages(guide.id),
            await stage_output.list_regions(guide.id),
            await stage_output.list_steps(guide.id),
            await stage_output.list_parts(guide.id),
        ]

    for index, result in enumerate(results):
        _assert_is_domain_only(result, f"call[{index}]")


# --------------------------------------------------------------------------- AC6


async def test_two_guides_cannot_share_a_public_slug(session: AsyncSession) -> None:
    """AC6. The slug is burned into a printed QR code; a collision silently reroutes it."""
    repository = GuideRepository(session)
    with pytest.raises(IntegrityError, match="public_slug"):
        async with session.begin():
            await repository.create(_guide("sameslug"))
            await repository.create(_guide("sameslug"))


# --------------------------------------------------------------------------- D-015.4


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("source_blob_key", "../../etc/passwd" + "a" * 48),
        ("source_blob_key", "A" * 64),
        ("public_slug", "../admin"),
    ],
)
async def test_database_rejects_a_key_that_never_passed_through_the_domain(
    session: AsyncSession, column: str, value: str
) -> None:
    """D-015.4. The CHECK is the backstop for any write that did not go through Pydantic.

    Written with raw SQL on purpose: a test that builds a `Guide` first proves only that
    Pydantic works, which P0-02 already proves. This proves the *database* refuses it.
    """
    statement = text(
        "INSERT INTO guides (id, source_filename, source_blob_key, public_slug, status, "
        "created_at, updated_at) VALUES (:id, 'm.pdf', :blob, :slug, 'RECEIVED', "
        ":now, :now)"
    )
    parameters = {
        "id": uuid.uuid4(),
        "blob": value if column == "source_blob_key" else DIGEST_A,
        "slug": value if column == "public_slug" else "guide009",
        "now": datetime.now(UTC),
    }
    with pytest.raises((IntegrityError, DBAPIError), match="check constraint"):
        async with session.begin():
            await session.execute(statement, parameters)


# --------------------------------------------------------------------------- AC1


async def test_deleting_a_guide_cascades_to_every_child_table(session: AsyncSession) -> None:
    """AC1. Proven by counting rows after the delete, not by reading `ondelete` back."""
    guide = _guide()
    page = _page(guide.id)
    region = _region(page.id)
    async with session.begin():
        await GuideRepository(session).create(guide)
        stage_output = StageOutputRepository(session)
        await stage_output.replace(guide.id, GuideStatus.RASTERIZED, StageOutput(rows=[page]))
        await stage_output.replace(guide.id, GuideStatus.LAID_OUT, StageOutput(rows=[region]))
        await stage_output.replace(
            guide.id, GuideStatus.SEGMENTED, StageOutput(rows=[_step(guide.id, 1, [region.id])])
        )
        await stage_output.replace(
            guide.id, GuideStatus.ENRICHED, StageOutput(rows=[_part(guide.id)])
        )
        session.add(
            GuideVersionRow(
                id=uuid.uuid4(),
                guide_id=guide.id,
                version_number=1,
                published_at=datetime.now(UTC),
                # `document` is NOT NULL from 0002 on (P0-09 AC5); the shape only has to
                # be a JSON object here, because this test is about the cascade.
                document={"steps": []},
            )
        )
        session.add(
            JobRow(
                id=uuid.uuid4(),
                guide_id=guide.id,
                stage=GuideStatus.RASTERIZED,
                # `JobRow` carries no client-side default: a job's state and attempt
                # count arrive from `ports.JobRecord`, which already defaults them
                # (D-014.1 keeps generation in the application, in one place).
                state=JobState.PENDING,
                attempts=0,
                created_at=datetime.now(UTC),
                next_attempt_at=datetime.now(UTC),
            )
        )

    async with session.begin():
        await session.execute(text("DELETE FROM guides WHERE id = :id"), {"id": guide.id})

    async with session.begin():
        remaining = {
            table: (await session.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
            for table in sorted(EXPECTED_TABLES)
        }
    assert remaining == dict.fromkeys(sorted(EXPECTED_TABLES), 0)


# --------------------------------------------------------------------------- AC4 / D-007


@pytest.mark.parametrize("stage", sorted(STAGE_OUTPUT_ROWS))
async def test_replacing_one_stage_output_leaves_every_other_stage_intact(
    session: AsyncSession, stage: GuideStatus
) -> None:
    """AC4/D-007/D-019, over all four stages rather than the one that cannot fail.

    This ran only against SEGMENTED, whose table is the only one with no dependent rows,
    so the single case it picked was the only case incapable of failing (M1 H1). Three of
    the four now assert what D-007 says: a stage replaces its own rows and nothing else.
    The fourth asserts what D-019 amended it to -- replacing RASTERIZED's pages takes
    LAID_OUT's regions with them through `ON DELETE CASCADE`, deliberately, because a
    region that outlived a re-rasterization would describe an image that has changed. The
    runner's half of that amendment, the successor job that rebuilds the layout, is
    asserted in `test_pipeline.py`; nothing here enqueues anything.
    """
    guide = _guide()
    page = _page(guide.id)
    region = _region(page.id)
    step = _step(guide.id, 1, [region.id])
    part = _part(guide.id)
    seeded: dict[GuideStatus, list[Any]] = {
        GuideStatus.RASTERIZED: [page],
        GuideStatus.LAID_OUT: [region],
        GuideStatus.SEGMENTED: [step],
        GuideStatus.ENRICHED: [part],
    }
    replacement: dict[GuideStatus, list[Any]] = {
        GuideStatus.RASTERIZED: [_page(guide.id, 1), _page(guide.id, 2)],
        # Regions and parts come back ordered by id, which is random here, so the
        # expected list is put in that order rather than the assertion being loosened.
        GuideStatus.LAID_OUT: sorted([_region(page.id), _region(page.id)], key=lambda r: r.id),
        GuideStatus.SEGMENTED: [_step(guide.id, 1), _step(guide.id, 2)],
        GuideStatus.ENRICHED: sorted(
            [_part(guide.id, "cam lock"), _part(guide.id, "dowel")], key=lambda r: r.id
        ),
    }
    readers = {
        GuideStatus.RASTERIZED: StageOutputRepository.list_pages,
        GuideStatus.LAID_OUT: StageOutputRepository.list_regions,
        GuideStatus.SEGMENTED: StageOutputRepository.list_steps,
        GuideStatus.ENRICHED: StageOutputRepository.list_parts,
    }

    stage_output = StageOutputRepository(session)
    async with session.begin():
        await GuideRepository(session).create(guide)
        for seeded_stage, rows in seeded.items():
            await stage_output.replace(guide.id, seeded_stage, StageOutput(rows=rows))

    async with session.begin():
        await stage_output.replace(guide.id, stage, StageOutput(rows=replacement[stage]))

    # D-019: pages are the only output anything else depends on, and the dependant is
    # LAID_OUT's regions. Everything else is expected to survive untouched.
    expected = dict(seeded)
    expected[stage] = replacement[stage]
    if stage is GuideStatus.RASTERIZED:
        expected[GuideStatus.LAID_OUT] = []

    async with session.begin():
        for other, rows in expected.items():
            assert await readers[other](stage_output, guide.id) == rows, (
                f"replacing {stage.value} left {other.value} holding the wrong rows"
            )


async def test_a_patch_rewrites_a_field_on_an_earlier_stages_row(session: AsyncSession) -> None:
    """D-018's second half: an output that is a field, not a row.

    `replace` resets every field the patches name before applying them, across the whole
    guide, so a second run that patches fewer rows cannot leave the first run's values
    standing beside its own.
    """
    guide = _guide()
    first = _step(guide.id, 1)
    second = _step(guide.id, 2)
    stage_output = StageOutputRepository(session)
    async with session.begin():
        await GuideRepository(session).create(guide)
        await stage_output.replace(
            guide.id, GuideStatus.SEGMENTED, StageOutput(rows=[first, second])
        )
        await stage_output.replace(
            guide.id,
            GuideStatus.ENRICHED,
            StageOutput(
                rows=[_part(guide.id)],
                patches=[
                    RowPatch(target=Step, row_id=row.id, fields={"instruction_text": "run 1"})
                    for row in (first, second)
                ],
            ),
        )
    async with session.begin():
        assert [s.instruction_text for s in await stage_output.list_steps(guide.id)] == [
            "run 1",
            "run 1",
        ]

    async with session.begin():
        await stage_output.replace(
            guide.id,
            GuideStatus.ENRICHED,
            StageOutput(
                rows=[_part(guide.id)],
                patches=[
                    RowPatch(target=Step, row_id=first.id, fields={"instruction_text": "run 2"})
                ],
            ),
        )
    async with session.begin():
        assert [s.instruction_text for s in await stage_output.list_steps(guide.id)] == [
            "run 2",
            None,
        ], "a narrower re-run left the previous run's text on the row it no longer patches"


async def test_a_patch_that_matches_no_row_raises(session: AsyncSession) -> None:
    """A stage whose enrichment landed nowhere must not report success (B-009's rule)."""
    guide = _guide()
    stage_output = StageOutputRepository(session)
    async with session.begin():
        await GuideRepository(session).create(guide)
    with pytest.raises(ValueError, match="matched no row"):
        async with session.begin():
            await stage_output.replace(
                guide.id,
                GuideStatus.ENRICHED,
                StageOutput(
                    patches=[
                        RowPatch(target=Step, row_id=uuid.uuid4(), fields={"instruction_text": "x"})
                    ]
                ),
            )


async def test_a_patch_may_not_name_a_field_that_cannot_be_reset(session: AsyncSession) -> None:
    """`replace` resets what the patches name, so the field must have an absent value.

    A non-nullable column has none (D-014.4), so patching one would make the reset either
    a lie or an IntegrityError at a statement far from the stage that caused it.
    """
    guide = _guide()
    async with session.begin():
        await GuideRepository(session).create(guide)
    with pytest.raises(ValueError, match="not nullable"):
        async with session.begin():
            await StageOutputRepository(session).replace(
                guide.id,
                GuideStatus.ENRICHED,
                StageOutput(
                    patches=[RowPatch(target=Step, row_id=uuid.uuid4(), fields={"ordinal": 9})]
                ),
            )


async def test_rerunning_a_stage_with_identical_ids_overwrites_the_previous_rows(
    session: AsyncSession,
) -> None:
    """D-007 plus D-014.1: a retried stage writes the *same* primary keys, new values.

    That combination is what makes a retry a detectable duplicate rather than a second
    row -- and it is also the one case SQLAlchemy's identity map gets wrong by default. A
    session that read the old row earlier is handed its stale in-memory copy on the next
    read, so the re-run looks like it did nothing. The read is deliberately performed
    between the two writes to put the old row in that map.
    """
    guide = _guide()
    step_id = uuid.uuid4()
    first = Step(id=step_id, guide_id=guide.id, ordinal=1, instruction_text="first pass")
    second = Step(id=step_id, guide_id=guide.id, ordinal=1, instruction_text="second pass")
    stage_output = StageOutputRepository(session)

    async with session.begin():
        await GuideRepository(session).create(guide)
        await stage_output.replace(guide.id, GuideStatus.SEGMENTED, StageOutput(rows=[first]))
    async with session.begin():
        assert await stage_output.list_steps(guide.id) == [first]
    async with session.begin():
        await stage_output.replace(guide.id, GuideStatus.SEGMENTED, StageOutput(rows=[second]))

    async with session.begin():
        assert await stage_output.list_steps(guide.id) == [second]


async def test_stage_replacement_is_scoped_to_one_guide(session: AsyncSession) -> None:
    """AC4. The deletion key is `(guide_id, stage)`; a sibling guide's rows are not output."""
    mine = _guide("guide001")
    theirs = _guide("guide002")
    stage_output = StageOutputRepository(session)
    async with session.begin():
        await GuideRepository(session).create(mine)
        await GuideRepository(session).create(theirs)
        await stage_output.replace(
            mine.id, GuideStatus.SEGMENTED, StageOutput(rows=[_step(mine.id, 1)])
        )
        await stage_output.replace(
            theirs.id, GuideStatus.SEGMENTED, StageOutput(rows=[_step(theirs.id, 1)])
        )

    async with session.begin():
        await stage_output.replace(mine.id, GuideStatus.SEGMENTED, StageOutput())

    async with session.begin():
        assert await stage_output.list_steps(mine.id) == []
        assert len(await stage_output.list_steps(theirs.id)) == 1


async def test_a_rolled_back_replacement_leaves_the_previous_output_in_place(
    session: AsyncSession,
) -> None:
    """AC4, "within one transaction". The delete must not outlive a failed insert.

    Without one transaction, a stage that deletes its old rows and then raises has
    destroyed output nothing will rewrite, and the guide is silently missing a stage.
    """
    guide = _guide()
    original = _step(guide.id, 1)
    stage_output = StageOutputRepository(session)
    async with session.begin():
        await GuideRepository(session).create(guide)
        await stage_output.replace(guide.id, GuideStatus.SEGMENTED, StageOutput(rows=[original]))

    with pytest.raises(RuntimeError, match="stage blew up"):
        async with session.begin():
            await stage_output.replace(
                guide.id, GuideStatus.SEGMENTED, StageOutput(rows=[_step(guide.id, 2)])
            )
            raise RuntimeError("stage blew up")

    async with session.begin():
        assert await stage_output.list_steps(guide.id) == [original]


async def test_replace_rejects_a_stage_that_produces_no_rows(session: AsyncSession) -> None:
    """`PUBLISHED` is a human action and `DRAFTED` is assembly; neither owns rows.

    Accepting them would silently delete nothing and insert nothing, which reads as
    success. `RECEIVED` and `FAILED` are not stages at all (D-015.3).
    """
    with pytest.raises(ValueError, match="PUBLISHED"):
        async with session.begin():
            await StageOutputRepository(session).replace(
                uuid.uuid4(), GuideStatus.PUBLISHED, StageOutput()
            )


async def test_replace_rejects_a_row_the_stage_does_not_produce(session: AsyncSession) -> None:
    """A `Part` handed to SEGMENTED would otherwise delete the steps and insert nothing."""
    guide = _guide()
    async with session.begin():
        await GuideRepository(session).create(guide)
    with pytest.raises(TypeError, match="Part"):
        async with session.begin():
            await StageOutputRepository(session).replace(
                guide.id, GuideStatus.SEGMENTED, StageOutput(rows=[_part(guide.id)])
            )


# --------------------------------------------------------------------------- D-015.5


async def test_a_statement_outside_an_explicit_transaction_raises(session: AsyncSession) -> None:
    """D-015.5. The caller owns the transaction, and the session will not open one for it.

    With autobegin left on, a repository read would quietly start a transaction, and the
    P0-06 runner's `async with session.begin()` would then raise "a transaction is already
    begun" -- or worse, a `JobQueue` write would land in a transaction nobody commits.
    Disabling autobegin turns that from a latent ordering bug into an immediate error.
    """
    with pytest.raises(InvalidRequestError, match=r"(?i)autobegin"):
        await GuideRepository(session).get(uuid.uuid4())


async def test_a_co_tenant_write_commits_with_the_repository_write(session: AsyncSession) -> None:
    """D-015.5, the positive half: one session, one transaction, both writes durable.

    The co-tenant is the real `JobQueue.enqueue` (P0-05), which by D-015.5 is constructed
    with this same session and emits onto this same open transaction. It was a raw INSERT
    stand-in until P0-05 landed. If this test ever needs a second session to pass, the
    contract P0-06 AC5 relies on is gone.
    """
    guide = _guide()
    async with session.begin():
        await GuideRepository(session).create(guide)
        await PostgresJobQueue(session).enqueue(guide.id, GuideStatus.RASTERIZED)

    async with session.begin():
        assert await GuideRepository(session).get(guide.id) is not None
        count = (await session.execute(select(JobRow.id).where(JobRow.guide_id == guide.id))).all()
    assert len(count) == 1


async def test_a_co_tenant_write_rolls_back_with_the_repository_write(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """The failure D-015.5 names: the status write commits and the job insert does not.

    Verified on a *separate* connection, because asserting through the same session could
    be satisfied by the identity map rather than by what the database holds.
    """
    guide = _guide()
    job_id: uuid.UUID | None = None
    with pytest.raises(RuntimeError, match="stage blew up"):
        async with session.begin():
            await GuideRepository(session).create(guide)
            job = await PostgresJobQueue(session).enqueue(guide.id, GuideStatus.RASTERIZED)
            job_id = job.id
            raise RuntimeError("stage blew up")
    assert job_id is not None, "enqueue never ran, so the rollback below proves nothing"

    async def _counts(connection: AsyncConnection) -> tuple[int, int]:
        guides = await connection.execute(
            text("SELECT count(*) FROM guides WHERE id = :id"), {"id": guide.id}
        )
        jobs = await connection.execute(
            text("SELECT count(*) FROM jobs WHERE id = :id"), {"id": job_id}
        )
        return guides.scalar_one(), jobs.scalar_one()

    async with engine.connect() as connection:
        assert await _counts(connection) == (0, 0)


# --------------------------------------------------------------------------- D-014


async def test_timestamps_survive_the_round_trip_as_the_same_instant(
    session: AsyncSession,
) -> None:
    """D-014.2. TIMESTAMPTZ stores an instant; a naive column would silently shift it.

    Constructed at a non-UTC offset on purpose: a column declared without `timezone=True`
    accepts the value, strips the zone, and reads back five and a half hours wrong.
    """
    moment = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    guide = Guide(
        source_filename="manual.pdf",
        source_blob_key=DIGEST_A,
        public_slug="guide001",
        created_at=moment,
        updated_at=moment,
    )
    async with session.begin():
        await GuideRepository(session).create(guide)
    async with session.begin():
        fetched = await GuideRepository(session).get(guide.id)

    assert fetched is not None
    assert fetched.created_at == moment
