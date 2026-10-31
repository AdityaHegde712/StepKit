"""The pipeline state machine and stage runner (P0-06, D-007, D-015.5, D-016.1).

**Two halves, deliberately separated.** The transition table and the error sanitiser are
pure data and pure functions, so their tests need no container and run in
`uv run poe test-unit`. Everything that claims a *transaction* boundary needs a real
Postgres: AC5's whole content is that two writes share one fate, and nothing short of a
database that can roll back can show that.

**AC2 is enumerated, not listed.** The illegal-pair tests iterate
`product(GuideStatus, GuideStatus)` and split it with the table itself, so adding a
`GuideStatus` covers the new pairs without editing this file. A hand-written list of
illegal pairs is a list that goes stale the first time the enum grows -- and it would go
stale silently, which is the whole failure mode AC2 exists to prevent.

**On the negative controls for AC5** (`..._share_one_transaction`, `..._enqueue_explodes`):
both work by making one write in the runner's transaction fail *after* it has emitted its
statement, then asserting that **nothing** survived. They are written as a pair because a
lost wakeup has two shapes -- the job committed without the status, and the status
committed without the job -- and one probe can only see one of them.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, MutableMapping, Sequence
from datetime import UTC, datetime
from itertools import pairwise, product
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_core.domain import Guide, GuideStatus, Page, Part, Step
from stepkit_core.pipeline.runner import (
    StageFailed,
    StageFn,
    StageRunner,
    enqueue_stage,
    summarise_failure,
)
from stepkit_core.pipeline.stages import FIRST_STAGE, STAGE_SUCCESSOR, STAGE_TARGETS
from stepkit_core.pipeline.transitions import (
    LEGAL_TRANSITIONS,
    IllegalTransition,
    check_job_target,
    check_transition,
)
from stepkit_core.ports import JobState
from stepkit_core.store.repositories import GuideRepository, StageOutputRepository

DIGEST = "d" * 64
#: Deterministic ids, so "byte-identical" (AC3) is a property of the runner rather than an
#: accident of two `uuid4()` calls happening to be compared against themselves.
IDS_NAMESPACE = uuid.UUID("11111111-2222-3333-4444-555555555555")

ALL_STATUSES = tuple(GuideStatus)
ALL_PAIRS = tuple(product(ALL_STATUSES, ALL_STATUSES))
LEGAL_PAIRS = tuple((a, b) for a, b in ALL_PAIRS if b in LEGAL_TRANSITIONS[a])
ILLEGAL_PAIRS = tuple(pair for pair in ALL_PAIRS if pair not in LEGAL_PAIRS)


class BoomError(RuntimeError):
    """A stage failure with a message a test can look for."""


def _uid(label: str) -> uuid.UUID:
    return uuid.uuid5(IDS_NAMESPACE, label)


def _guide(slug: str = "pipeline01") -> Guide:
    return Guide(source_filename="manual.pdf", source_blob_key=DIGEST, public_slug=slug)


async def _create_guide(session: AsyncSession, slug: str = "pipeline01") -> Guide:
    guide = _guide(slug)
    async with session.begin():
        await GuideRepository(session).create(guide)
    return guide


async def _page_stage(guide: Guide, outputs: StageOutputRepository) -> Sequence[Page]:
    """A RASTERIZED stand-in. Fixed ids, so a re-run writes the same primary keys."""
    return [
        Page(
            id=_uid(f"page-{ordinal}"),
            guide_id=guide.id,
            ordinal=ordinal,
            width_px=1654,
            height_px=2339,
            image_blob_key=DIGEST,
        )
        for ordinal in (1, 2, 3)
    ]


async def _step_stage(guide: Guide, outputs: StageOutputRepository) -> Sequence[Step]:
    return [
        Step(
            id=_uid(f"step-{ordinal}"),
            guide_id=guide.id,
            ordinal=ordinal,
            instruction_text="written by a previous enrichment run",
        )
        for ordinal in (1, 2)
    ]


async def _part_stage(guide: Guide, outputs: StageOutputRepository) -> Sequence[Part]:
    return [Part(id=_uid("part-1"), guide_id=guide.id, name="cam lock", quantity=4)]


async def _exploding_stage(guide: Guide, outputs: StageOutputRepository) -> Sequence[Page]:
    raise BoomError("the rasterizer gave up")


async def _empty_stage(guide: Guide, outputs: StageOutputRepository) -> Sequence[Page]:
    return ()


STAGES: Mapping[GuideStatus, StageFn] = {
    GuideStatus.RASTERIZED: _page_stage,
    GuideStatus.SEGMENTED: _step_stage,
    GuideStatus.ENRICHED: _part_stage,
}


def _normalise(value: Any) -> Any:
    """Collapse the two spellings D-014 permits for one instant before comparing.

    Timestamps round-trip carrying their original UTC offset, so `12:00+00:00` and
    `13:00+01:00` are one instant with two texts. A byte comparison that skipped this
    would be comparing time zones.
    """
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, list):
        return [_normalise(item) for item in value]
    return value


async def _dump(session: AsyncSession, table: str, order: str) -> str:
    rows = (await session.execute(text(f"SELECT * FROM {table} ORDER BY {order}"))).mappings().all()
    return json.dumps([{k: _normalise(v) for k, v in row.items()} for row in rows], sort_keys=True)


async def _rows(session: AsyncSession, table: str) -> list[dict[str, Any]]:
    result = await session.execute(text(f"SELECT * FROM {table}"))
    return [dict(row) for row in result.mappings()]


# ---------------------------------------------------------------------------
# AC1 / AC1a / AC2 -- the transition table. No container needed.
# ---------------------------------------------------------------------------


def test_legal_transitions_is_a_frozen_mapping_of_frozen_sets() -> None:
    """AC1: declared as data, and data a caller cannot edit from across the codebase.

    Asserted by type rather than by attempting the write. The first version of this test
    did `LEGAL_TRANSITIONS[RECEIVED] = frozenset()` inside `pytest.raises(TypeError)`; on
    a plain dict that does not raise, it *succeeds*, and every test that imported the
    table afterwards in the same process ran against an emptied row -- 30 collateral
    failures with nothing wrong in them (B-012, and B-008's rule). A probe for
    immutability must not be the thing that breaks it.
    """
    assert not isinstance(LEGAL_TRANSITIONS, MutableMapping), type(LEGAL_TRANSITIONS)
    assert not isinstance(STAGE_SUCCESSOR, MutableMapping), type(STAGE_SUCCESSOR)
    for current, targets in LEGAL_TRANSITIONS.items():
        assert isinstance(targets, frozenset), f"{current}'s targets are mutable: {type(targets)}"


def test_the_table_has_an_entry_for_every_guide_status() -> None:
    """A status missing from the table is a `KeyError` in the worker, not a rejection."""
    missing = sorted(status.value for status in GuideStatus if status not in LEGAL_TRANSITIONS)
    assert not missing, f"no transition row for {missing}"


@pytest.mark.parametrize(("current", "target"), ILLEGAL_PAIRS)
def test_every_illegal_pair_raises_illegal_transition(
    current: GuideStatus, target: GuideStatus
) -> None:
    """AC2, enumerated over the product so a new `GuideStatus` is covered unedited."""
    with pytest.raises(IllegalTransition):
        check_transition(current, target)


@pytest.mark.parametrize(("current", "target"), LEGAL_PAIRS)
def test_every_legal_pair_is_permitted(current: GuideStatus, target: GuideStatus) -> None:
    check_transition(current, target)


def test_the_illegal_transition_message_names_both_statuses() -> None:
    with pytest.raises(IllegalTransition) as caught:
        check_transition(GuideStatus.RECEIVED, GuideStatus.PUBLISHED)
    message = str(caught.value)
    assert "RECEIVED" in message and "PUBLISHED" in message, message


@pytest.mark.parametrize("stage", sorted(STAGE_TARGETS))
def test_a_stage_may_re_run_against_a_guide_that_already_holds_its_target_status(
    stage: GuideStatus,
) -> None:
    """The claim fence makes this a normal event, not a corruption (P0-05, D-015.5).

    `complete` is fenced on `(claimed_by, claimed_at)`, so a worker that overran the
    visibility timeout updates zero rows and is never told. The job is reclaimed and the
    stage runs again -- against a guide that already holds that stage's target status. A
    table without this self-loop marks a perfectly healthy guide `FAILED`.
    """
    check_transition(stage, stage)


@pytest.mark.parametrize("stage", sorted(STAGE_TARGETS))
def test_every_stage_target_is_reachable_again_from_failed(stage: GuideStatus) -> None:
    """PLAN.md 2.1: a failed stage is retried without redoing upstream work."""
    check_transition(GuideStatus.FAILED, stage)


@pytest.mark.parametrize("current", sorted(set(ALL_STATUSES) - {GuideStatus.PUBLISHED}))
def test_failed_is_reachable_from_every_status_a_stage_may_run_against(
    current: GuideStatus,
) -> None:
    """AC4's escape hatch, asserted rather than defended (B-011's rule).

    The runner does not route its `FAILED` write through `check_transition`: by the time
    it runs, `check_transition(current, stage)` has already passed, so a check there could
    never fire and would be a defence no probe can turn red (B-009). The relationship that
    makes the omission safe is asserted here instead, so narrowing the table is a red test.
    """
    assert GuideStatus.FAILED in LEGAL_TRANSITIONS[current]


def test_published_is_terminal() -> None:
    """Nothing reruns a published guide. Re-publishing mints a version (PLAN.md 2.4)."""
    assert LEGAL_TRANSITIONS[GuideStatus.PUBLISHED] == frozenset()


@pytest.mark.parametrize("current", ALL_STATUSES)
@pytest.mark.parametrize("target", [GuideStatus.RECEIVED, GuideStatus.FAILED])
def test_received_and_failed_are_never_job_targets(
    current: GuideStatus, target: GuideStatus
) -> None:
    """AC1a. `JobRecord.stage` is a `GuideStatus`, so both are representable (D-015.3).

    No field constraint can reject them, because legality depends on the guide's current
    status too. The transition table is the only place that can see both.
    """
    with pytest.raises(IllegalTransition):
        check_job_target(current, target)


def test_published_is_not_a_job_target() -> None:
    """Publishing is a human action (ports/__init__.py), never a queued stage."""
    with pytest.raises(IllegalTransition):
        check_job_target(GuideStatus.DRAFTED, GuideStatus.PUBLISHED)
    check_transition(GuideStatus.DRAFTED, GuideStatus.PUBLISHED)


def test_the_job_targets_are_exactly_the_stages_that_have_a_successor_entry() -> None:
    assert frozenset(STAGE_SUCCESSOR) == STAGE_TARGETS
    assert FIRST_STAGE in STAGE_TARGETS


def test_the_successor_chain_is_the_plan_md_pipeline() -> None:
    """The happy path, walked from `FIRST_STAGE`, must visit every stage target once."""
    walked: list[GuideStatus] = []
    stage: GuideStatus | None = FIRST_STAGE
    while stage is not None:
        assert stage not in walked, f"the successor chain loops at {stage}"
        walked.append(stage)
        stage = STAGE_SUCCESSOR[stage]
    assert frozenset(walked) == STAGE_TARGETS
    for current, nxt in pairwise(walked):
        check_transition(current, nxt)


# ---------------------------------------------------------------------------
# AC4 -- the sanitised failure summary. No container needed.
# ---------------------------------------------------------------------------


def _raise_through_a_named_frame(exc: BaseException) -> BaseException:
    try:
        raise exc
    except BaseException as caught:
        return caught


def test_the_summary_names_the_exception_type_and_the_raising_function() -> None:
    """Probed from the docstring's claim, not from what was convenient to emit (B-007)."""
    summary = summarise_failure(_raise_through_a_named_frame(BoomError("the rasterizer gave up")))
    assert "Boom" in summary, summary
    assert "the rasterizer gave up" in summary, summary
    assert "_raise_through_a_named_frame" in summary, summary


def test_the_summary_redacts_a_connection_string() -> None:
    """A DSN in an exception message is the likeliest secret on this path (M1 SEC)."""
    dsn = "postgresql+asyncpg://stepkit:hunter2@db.internal:5432/stepkit"
    summary = summarise_failure(
        _raise_through_a_named_frame(BoomError(f"could not connect to {dsn}"))
    )
    assert "hunter2" not in summary, summary
    assert "db.internal" not in summary, summary


def test_the_summary_redacts_absolute_filesystem_paths() -> None:
    windows = r"C:\Users\someone\Projects\StepKit\data\blobs\deadbeef.png"
    posix = "/var/secrets/stepkit/service-account.json"
    summary = summarise_failure(
        _raise_through_a_named_frame(BoomError(f"missing {windows} and {posix}"))
    )
    assert "someone" not in summary, summary
    assert "service-account" not in summary, summary


def test_the_summary_keeps_only_the_basename_of_each_traceback_frame() -> None:
    """AC4 wants the traceback; D-014.3 forbids leaking where this process lives."""
    summary = summarise_failure(_raise_through_a_named_frame(BoomError("x")))
    assert "test_pipeline.py" in summary, summary
    assert "packages" not in summary, summary


def test_the_summary_fits_guide_last_error() -> None:
    """`Guide.last_error` caps at 2000 with `extra="forbid"`; overflow is a ValidationError.

    A truncation error there is the signal that someone wrote `repr(exc)` (D-014.3), so
    the assertion is that a real `Guide` accepts the value, not merely that it is short.
    """
    summary = summarise_failure(_raise_through_a_named_frame(BoomError("x" * 50_000)))
    assert len(summary) <= 2000, len(summary)
    guide = _guide()
    guide.last_error = summary


def test_the_summary_includes_a_chained_cause() -> None:
    """A stage failure's real reason is usually one `raise ... from` down."""
    try:
        try:
            raise ValueError("the page is not a page")
        except ValueError as inner:
            raise BoomError("rasterize failed") from inner
    except BoomError as outer:
        summary = summarise_failure(outer)
    assert "ValueError" in summary, summary
    assert "the page is not a page" in summary, summary


# ---------------------------------------------------------------------------
# AC3 / AC4 / AC4a / AC5 -- the runner, against a real Postgres.
# ---------------------------------------------------------------------------

integration = pytest.mark.integration


@integration
async def test_a_successful_stage_writes_its_rows_and_advances_the_status(
    session: AsyncSession,
) -> None:
    guide = await _create_guide(session)
    advanced = await StageRunner(session, STAGES).run(guide.id, FIRST_STAGE)
    assert advanced.status is GuideStatus.RASTERIZED
    async with session.begin():
        pages = await StageOutputRepository(session).list_pages(guide.id)
        stored = await GuideRepository(session).get(guide.id)
    assert [page.ordinal for page in pages] == [1, 2, 3]
    assert stored is not None
    assert stored.status is GuideStatus.RASTERIZED
    assert stored.last_error is None


@integration
async def test_running_the_same_stage_twice_produces_byte_identical_rows(
    session: AsyncSession,
) -> None:
    """AC3, D-007. The second run is also the self-transition the claim fence forces."""
    guide = await _create_guide(session)
    runner = StageRunner(session, STAGES)
    await runner.run(guide.id, FIRST_STAGE)
    async with session.begin():
        first = await _dump(session, "pages", "ordinal")
    await runner.run(guide.id, FIRST_STAGE)
    async with session.begin():
        second = await _dump(session, "pages", "ordinal")
        stored = await GuideRepository(session).get(guide.id)
    assert first == second, "a re-run of RASTERIZED did not reproduce its own rows"
    assert stored is not None
    assert stored.status is GuideStatus.RASTERIZED


@integration
async def test_a_re_run_does_not_fail_a_guide_that_already_holds_the_target_status(
    session: AsyncSession,
) -> None:
    """The overrun-claim hazard, end to end (P0-05's third handoff)."""
    guide = await _create_guide(session)
    runner = StageRunner(session, STAGES)
    await runner.run(guide.id, FIRST_STAGE)
    await runner.run(guide.id, FIRST_STAGE)
    async with session.begin():
        stored = await GuideRepository(session).get(guide.id)
    assert stored is not None
    assert stored.status is GuideStatus.RASTERIZED, "a healthy re-run marked the guide FAILED"
    assert stored.last_error is None


@integration
async def test_a_stage_exception_sets_failed_and_leaves_prior_output_intact(
    session: AsyncSession,
) -> None:
    """AC4. The failing stage's partial writes roll back; the previous stage's survive."""
    guide = await _create_guide(session)
    await StageRunner(session, STAGES).run(guide.id, FIRST_STAGE)
    async with session.begin():
        before = await _dump(session, "pages", "ordinal")

    failing: Mapping[GuideStatus, StageFn] = {**STAGES, GuideStatus.LAID_OUT: _exploding_stage}
    with pytest.raises(StageFailed):
        await StageRunner(session, failing).run(guide.id, GuideStatus.LAID_OUT)

    async with session.begin():
        after = await _dump(session, "pages", "ordinal")
        stored = await GuideRepository(session).get(guide.id)
    assert after == before, "a failed stage disturbed the previous stage's output"
    assert stored is not None
    assert stored.status is GuideStatus.FAILED
    assert stored.last_error is not None
    assert "Boom" in stored.last_error, stored.last_error


@integration
async def test_a_failing_stage_rolls_back_its_own_partial_output(
    session: AsyncSession,
) -> None:
    """D-007's delete-and-insert must not outlive the exception that followed it."""
    guide = await _create_guide(session)
    runner = StageRunner(session, STAGES)
    await runner.run(guide.id, FIRST_STAGE)

    async def wrote_then_raised(g: Guide, outputs: StageOutputRepository) -> Sequence[Page]:
        await outputs.replace(g.id, GuideStatus.RASTERIZED, [])
        raise BoomError("after the delete")

    with pytest.raises(StageFailed):
        await StageRunner(session, {GuideStatus.RASTERIZED: wrote_then_raised}).run(
            guide.id, FIRST_STAGE
        )
    async with session.begin():
        pages = await StageOutputRepository(session).list_pages(guide.id)
    assert len(pages) == 3, "a stage that deleted and then raised lost the previous output"


@integration
async def test_a_successful_stage_clears_a_previous_failures_last_error(
    session: AsyncSession,
) -> None:
    guide = await _create_guide(session)
    failing: Mapping[GuideStatus, StageFn] = {**STAGES, GuideStatus.RASTERIZED: _exploding_stage}
    with pytest.raises(StageFailed):
        await StageRunner(session, failing).run(guide.id, FIRST_STAGE)
    await StageRunner(session, STAGES).run(guide.id, FIRST_STAGE)
    async with session.begin():
        stored = await GuideRepository(session).get(guide.id)
    assert stored is not None
    assert stored.last_error is None, stored.last_error


@integration
async def test_a_failure_persists_a_summary_that_the_column_accepts(
    session: AsyncSession,
) -> None:
    """AC4 + P0-05's first handoff: the queue discards `error`; the runner is the sink."""
    guide = await _create_guide(session)

    async def huge(g: Guide, outputs: StageOutputRepository) -> Sequence[Page]:
        raise BoomError("postgresql://u:pw@h/db " + "y" * 50_000)

    with pytest.raises(StageFailed):
        await StageRunner(session, {GuideStatus.RASTERIZED: huge}).run(guide.id, FIRST_STAGE)
    async with session.begin():
        stored = await GuideRepository(session).get(guide.id)
    assert stored is not None
    assert stored.last_error is not None
    assert len(stored.last_error) <= 2000, len(stored.last_error)
    assert "pw@h" not in stored.last_error, stored.last_error


@integration
async def test_an_illegal_stage_for_this_guide_raises_and_writes_nothing(
    session: AsyncSession,
) -> None:
    """AC2 at the runner: a bogus job must not mark a healthy guide FAILED."""
    guide = await _create_guide(session)
    with pytest.raises(IllegalTransition):
        await StageRunner(session, STAGES).run(guide.id, GuideStatus.ENRICHED)
    async with session.begin():
        stored = await GuideRepository(session).get(guide.id)
        parts = await _rows(session, "parts")
    assert stored is not None
    assert stored.status is GuideStatus.RECEIVED, "an illegal job target moved the guide"
    assert stored.last_error is None
    assert parts == []


@integration
async def test_the_next_stage_is_enqueued_on_success(session: AsyncSession) -> None:
    """AC5's happy half: the successor exists after the runner returns."""
    guide = await _create_guide(session)
    await StageRunner(session, STAGES).run(guide.id, FIRST_STAGE)
    async with session.begin():
        jobs = await _rows(session, "jobs")
    assert [job["stage"] for job in jobs] == [GuideStatus.LAID_OUT.value], jobs
    assert jobs[0]["state"] == JobState.PENDING.value


@integration
async def test_the_last_stage_enqueues_nothing(session: AsyncSession) -> None:
    """`DRAFTED` has no successor: `PUBLISHED` is a human action, never a queued job."""
    guide = await _create_guide(session)
    async with session.begin():
        await GuideRepository(session).set_status(guide.id, GuideStatus.ENRICHED)
    await StageRunner(session, {GuideStatus.DRAFTED: _empty_stage}).run(
        guide.id, GuideStatus.DRAFTED
    )
    async with session.begin():
        jobs = await _rows(session, "jobs")
    assert jobs == [], jobs


@integration
async def test_the_enqueue_and_the_status_write_share_one_transaction(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5, negative control 1 of 2: the status write fails after the job was inserted.

    If the enqueue ran in its own committed transaction, the `jobs` row outlives this
    rollback and the guide carries a wakeup for a stage it never entered.
    """
    guide = await _create_guide(session)
    real = GuideRepository.set_status

    async def exploding(
        self: GuideRepository,
        guide_id: uuid.UUID,
        status: GuideStatus,
        *,
        last_error: str | None = None,
    ) -> Guide:
        written = await real(self, guide_id, status, last_error=last_error)
        if status is not GuideStatus.FAILED:
            raise BoomError("the status write failed at the end of the transaction")
        return written

    monkeypatch.setattr(GuideRepository, "set_status", exploding)
    with pytest.raises(StageFailed):
        await StageRunner(session, STAGES).run(guide.id, FIRST_STAGE)

    async with session.begin():
        jobs = await _rows(session, "jobs")
        pages = await _rows(session, "pages")
    assert jobs == [], "the successor job survived a rolled-back stage transaction"
    assert pages == [], "the stage output survived a rolled-back stage transaction"


@integration
async def test_nothing_commits_when_the_enqueue_explodes(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5, negative control 2 of 2: the enqueue fails after its own insert.

    If the status write had already been committed by an earlier transaction, the guide
    would sit at `RASTERIZED` with nothing queued -- the lost wakeup itself.
    """
    guide = await _create_guide(session)
    from stepkit_core.store.queue import PostgresJobQueue

    real = PostgresJobQueue.enqueue

    async def exploding(self: PostgresJobQueue, guide_id: uuid.UUID, stage: GuideStatus) -> Any:
        await real(self, guide_id, stage)
        raise BoomError("the enqueue failed after inserting")

    monkeypatch.setattr(PostgresJobQueue, "enqueue", exploding)
    with pytest.raises(StageFailed):
        await StageRunner(session, STAGES).run(guide.id, FIRST_STAGE)

    async with session.begin():
        jobs = await _rows(session, "jobs")
        pages = await _rows(session, "pages")
        stored = await GuideRepository(session).get(guide.id)
    assert jobs == [], "a job committed while the status write rolled back"
    assert pages == [], "stage output committed while the enqueue rolled back"
    assert stored is not None
    assert stored.status is GuideStatus.FAILED


@integration
async def test_rerunning_enriched_resets_the_instruction_text_it_wrote(
    session: AsyncSession,
) -> None:
    """AC4a. ENRICHED's output is split across `parts` and `steps.instruction_text`.

    Without the reset, a re-run leaves the previous run's prose beside this run's parts
    and the guide is silently a hybrid of two runs (D-007).
    """
    guide = await _create_guide(session)
    runner = StageRunner(session, STAGES)
    async with session.begin():
        await GuideRepository(session).set_status(guide.id, GuideStatus.LAID_OUT)
    await runner.run(guide.id, GuideStatus.SEGMENTED)
    async with session.begin():
        before = await StageOutputRepository(session).list_steps(guide.id)
    assert [step.instruction_text for step in before] == [
        "written by a previous enrichment run"
    ] * 2

    await runner.run(guide.id, GuideStatus.ENRICHED)
    async with session.begin():
        after = await StageOutputRepository(session).list_steps(guide.id)
        parts = await StageOutputRepository(session).list_parts(guide.id)
    assert [step.instruction_text for step in after] == [None, None], (
        "ENRICHED left the previous run's instruction text beside this run's parts"
    )
    assert len(parts) == 1
    assert [step.ordinal for step in after] == [1, 2], "the reset deleted SEGMENTED's rows"


@integration
async def test_a_non_row_producing_stage_may_not_return_rows(session: AsyncSession) -> None:
    """`DRAFTED` owns no table; rows returned there would be silently dropped."""
    guide = await _create_guide(session)
    async with session.begin():
        await GuideRepository(session).set_status(guide.id, GuideStatus.ENRICHED)
    with pytest.raises(StageFailed):
        await StageRunner(session, {GuideStatus.DRAFTED: _page_stage}).run(
            guide.id, GuideStatus.DRAFTED
        )


@integration
async def test_an_unregistered_stage_raises_without_touching_the_guide(
    session: AsyncSession,
) -> None:
    """A missing implementation is a wiring fault, not a guide fault. It must not FAIL it."""
    guide = await _create_guide(session)
    with pytest.raises(LookupError):
        await StageRunner(session, {}).run(guide.id, FIRST_STAGE)
    async with session.begin():
        stored = await GuideRepository(session).get(guide.id)
    assert stored is not None
    assert stored.status is GuideStatus.RECEIVED


@integration
async def test_enqueue_stage_rejects_a_target_the_guide_cannot_reach(
    session: AsyncSession,
) -> None:
    """AC1a at the seam P0-03 deferred it from: `enqueue` is routed through the table."""
    guide = await _create_guide(session)
    async with session.begin():
        with pytest.raises(IllegalTransition):
            await enqueue_stage(session, guide.id, GuideStatus.FAILED)
        with pytest.raises(IllegalTransition):
            await enqueue_stage(session, guide.id, GuideStatus.ENRICHED)
    async with session.begin():
        jobs = await _rows(session, "jobs")
    assert jobs == []


@integration
async def test_enqueue_stage_accepts_the_first_stage_and_joins_the_callers_transaction(
    session: AsyncSession,
) -> None:
    guide = await _create_guide(session)
    async with session.begin():
        record = await enqueue_stage(session, guide.id, FIRST_STAGE)
    assert record.stage is FIRST_STAGE
    async with session.begin():
        jobs = await _rows(session, "jobs")
    assert len(jobs) == 1


@integration
async def test_the_claimed_job_is_completed_in_the_stages_transaction(
    session: AsyncSession,
) -> None:
    """The port says `complete` runs in the transaction that wrote the output.

    `run` therefore accepts the claim. Without it a worker would complete the job in a
    second transaction, which is the window D-007 and AC5 both exist to close.
    """
    from stepkit_core.store.queue import PostgresJobQueue

    guide = await _create_guide(session)
    async with session.begin():
        await enqueue_stage(session, guide.id, FIRST_STAGE)
    async with session.begin():
        claimed = await PostgresJobQueue(session).claim("worker-1")
    assert claimed is not None

    await StageRunner(session, STAGES).run(guide.id, FIRST_STAGE, job=claimed)
    async with session.begin():
        jobs = {job["stage"]: job["state"] for job in await _rows(session, "jobs")}
    assert jobs[GuideStatus.RASTERIZED.value] == JobState.DONE.value, jobs
    assert jobs[GuideStatus.LAID_OUT.value] == JobState.PENDING.value, jobs


@integration
async def test_a_stage_failure_fails_the_claimed_job_and_writes_last_error(
    session: AsyncSession,
) -> None:
    from stepkit_core.store.queue import PostgresJobQueue

    guide = await _create_guide(session)
    async with session.begin():
        await enqueue_stage(session, guide.id, FIRST_STAGE)
    async with session.begin():
        claimed = await PostgresJobQueue(session).claim("worker-1")
    assert claimed is not None

    failing: Mapping[GuideStatus, StageFn] = {GuideStatus.RASTERIZED: _exploding_stage}
    with pytest.raises(StageFailed):
        await StageRunner(session, failing).run(guide.id, FIRST_STAGE, job=claimed)

    async with session.begin():
        jobs = await _rows(session, "jobs")
        stored = await GuideRepository(session).get(guide.id)
    assert len(jobs) == 1
    assert jobs[0]["state"] == JobState.FAILED.value, jobs
    assert jobs[0]["attempts"] == 1, jobs
    assert stored is not None
    assert stored.last_error is not None and "Boom" in stored.last_error


@integration
async def test_run_rejects_a_job_that_does_not_match_its_arguments(
    session: AsyncSession,
) -> None:
    """`guide_id`/`stage` and the claim are two statements of one fact; disagreeing is a bug."""
    from stepkit_core.ports import JobRecord

    guide = await _create_guide(session)
    job = JobRecord(guide_id=uuid.uuid4(), stage=GuideStatus.LAID_OUT)
    with pytest.raises(ValueError, match="does not match"):
        await StageRunner(session, STAGES).run(guide.id, FIRST_STAGE, job=job)


@integration
async def test_a_missing_guide_is_a_lookup_error_not_a_stage_failure(
    session: AsyncSession,
) -> None:
    with pytest.raises(LookupError):
        await StageRunner(session, STAGES).run(uuid.uuid4(), FIRST_STAGE)
