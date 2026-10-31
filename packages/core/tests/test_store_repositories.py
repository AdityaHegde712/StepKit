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
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from stepkit_core.domain import BBox, Guide, GuideStatus, Page, Part, Region, RegionKind, Step
from stepkit_core.ports import JobState
from stepkit_core.store.models import Base, GuideVersionRow, JobRow
from stepkit_core.store.repositories import (
    GuideNotFoundError,
    GuideRepository,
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
    """

    def _diff(connection: Any) -> list[Any]:
        context = MigrationContext.configure(connection)
        return list(compare_metadata(context, Base.metadata))

    async with engine.connect() as connection:
        differences = await connection.run_sync(_diff)
    assert differences == [], f"models and migration disagree: {differences}"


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
        await stage_output.replace(guide.id, GuideStatus.RASTERIZED, [page])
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
        await stage_output.replace(guide.id, GuideStatus.RASTERIZED, [page])
        await stage_output.replace(guide.id, GuideStatus.LAID_OUT, [region])
        await stage_output.replace(
            guide.id, GuideStatus.SEGMENTED, [_step(guide.id, 1, [region.id])]
        )
        await stage_output.replace(guide.id, GuideStatus.ENRICHED, [_part(guide.id)])
        session.add(
            GuideVersionRow(
                id=uuid.uuid4(), guide_id=guide.id, version_number=1, published_at=datetime.now(UTC)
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


async def test_replacing_one_stage_output_leaves_every_other_stage_intact(
    session: AsyncSession,
) -> None:
    """AC4/D-007. Re-running a stage replaces that stage's rows and nothing else."""
    guide = _guide()
    page = _page(guide.id)
    region = _region(page.id)
    part = _part(guide.id)
    stage_output = StageOutputRepository(session)
    async with session.begin():
        await GuideRepository(session).create(guide)
        await stage_output.replace(guide.id, GuideStatus.RASTERIZED, [page])
        await stage_output.replace(guide.id, GuideStatus.LAID_OUT, [region])
        await stage_output.replace(guide.id, GuideStatus.SEGMENTED, [_step(guide.id, 1)])
        await stage_output.replace(guide.id, GuideStatus.ENRICHED, [part])

    replacement = [_step(guide.id, 1), _step(guide.id, 2)]
    async with session.begin():
        await stage_output.replace(guide.id, GuideStatus.SEGMENTED, replacement)

    async with session.begin():
        assert await stage_output.list_steps(guide.id) == replacement
        assert await stage_output.list_pages(guide.id) == [page]
        assert await stage_output.list_regions(guide.id) == [region]
        assert await stage_output.list_parts(guide.id) == [part]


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
        await stage_output.replace(guide.id, GuideStatus.SEGMENTED, [first])
    async with session.begin():
        assert await stage_output.list_steps(guide.id) == [first]
    async with session.begin():
        await stage_output.replace(guide.id, GuideStatus.SEGMENTED, [second])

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
        await stage_output.replace(mine.id, GuideStatus.SEGMENTED, [_step(mine.id, 1)])
        await stage_output.replace(theirs.id, GuideStatus.SEGMENTED, [_step(theirs.id, 1)])

    async with session.begin():
        await stage_output.replace(mine.id, GuideStatus.SEGMENTED, [])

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
        await stage_output.replace(guide.id, GuideStatus.SEGMENTED, [original])

    with pytest.raises(RuntimeError, match="stage blew up"):
        async with session.begin():
            await stage_output.replace(guide.id, GuideStatus.SEGMENTED, [_step(guide.id, 2)])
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
            await StageOutputRepository(session).replace(uuid.uuid4(), GuideStatus.PUBLISHED, [])


async def test_replace_rejects_a_row_the_stage_does_not_produce(session: AsyncSession) -> None:
    """A `Part` handed to SEGMENTED would otherwise delete the steps and insert nothing."""
    guide = _guide()
    async with session.begin():
        await GuideRepository(session).create(guide)
    with pytest.raises(TypeError, match="Part"):
        async with session.begin():
            await StageOutputRepository(session).replace(
                guide.id, GuideStatus.SEGMENTED, [_part(guide.id)]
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

    The raw INSERT stands in for `JobQueue.enqueue` (P0-05), which by D-015.5 is
    constructed with this same session and emits onto this same open transaction. If this
    test ever needs a second session to pass, the contract P0-06 AC5 relies on is gone.
    """
    guide = _guide()
    async with session.begin():
        await GuideRepository(session).create(guide)
        await session.execute(
            text(
                "INSERT INTO jobs (id, guide_id, stage, state, attempts, created_at, "
                "next_attempt_at) VALUES (:id, :guide_id, 'RASTERIZED', 'pending', 0, "
                ":now, :now)"
            ),
            {"id": uuid.uuid4(), "guide_id": guide.id, "now": datetime.now(UTC)},
        )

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
    job_id = uuid.uuid4()
    with pytest.raises(RuntimeError, match="stage blew up"):
        async with session.begin():
            await GuideRepository(session).create(guide)
            await session.execute(
                text(
                    "INSERT INTO jobs (id, guide_id, stage, state, attempts, created_at, "
                    "next_attempt_at) VALUES (:id, :guide_id, 'RASTERIZED', 'pending', 0, "
                    ":now, :now)"
                ),
                {"id": job_id, "guide_id": guide.id, "now": datetime.now(UTC)},
            )
            raise RuntimeError("stage blew up")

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
