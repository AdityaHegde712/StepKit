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
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime, timedelta
from itertools import pairwise, product
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_core.domain import BBox, Guide, GuideStatus, Page, Part, Region, RegionKind, Step
from stepkit_core.pipeline.runner import (
    StageFailed,
    StageFn,
    StageRunner,
    enqueue_stage,
    publishable_summary,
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
from stepkit_core.store.models import STAGE_OUTPUT_ROWS, STAGE_OUTPUT_TABLES
from stepkit_core.store.queue import MAX_ATTEMPTS, PostgresJobQueue
from stepkit_core.store.repositories import (
    _STAGE_OUTPUT_TYPE,
    GuideRepository,
    RowPatch,
    StageOutput,
    StageOutputRepository,
)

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


#: What SEGMENTED puts in `steps.instruction_text`. Named for its author on purpose: the
#: first version of the AC4a probe seeded this from SEGMENTED while calling it "written by
#: a previous enrichment run", which disguised the provenance of the only value the test
#: looked at and made a probe for ENRICHED's reset pass without ENRICHED ever writing text
#: (M1 C2).
SEGMENTED_SEED = "seeded by SEGMENTED, never by an enricher"


def _enriched_text(label: str) -> str:
    return f"enriched on {label}"


async def _page_stage(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
    """A RASTERIZED stand-in. Fixed ids, so a re-run writes the same primary keys."""
    return StageOutput(
        rows=[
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
    )


async def _region_stage(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
    """A LAID_OUT stand-in, built from whatever pages RASTERIZED left behind.

    Reads through the repository rather than inventing page ids, because D-019's cascade
    is only observable if the regions genuinely hang off the pages that get deleted.
    """
    pages = await outputs.list_pages(guide.id)
    return StageOutput(
        rows=[
            Region(
                id=_uid(f"region-{page.ordinal}"),
                page_id=page.id,
                kind=RegionKind.DIAGRAM,
                bbox=BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0),
            )
            for page in pages
        ]
    )


async def _step_stage(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
    return StageOutput(
        rows=[
            Step(
                id=_uid(f"step-{ordinal}"),
                guide_id=guide.id,
                ordinal=ordinal,
                instruction_text=SEGMENTED_SEED,
            )
            for ordinal in (1, 2)
        ]
    )


async def _part_stage(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
    """An ENRICHED stand-in that writes **no** instruction text.

    Kept deliberately patch-free: it is the probe for "an enrichment that produces no
    prose leaves SEGMENTED's text alone". The enricher that does write prose is
    `_enriching_stage`, and conflating the two is M1 C2.
    """
    return StageOutput(
        rows=[Part(id=_uid("part-1"), guide_id=guide.id, name="cam lock", quantity=4)]
    )


def _enriching_stage(label: str) -> StageFn:
    """An ENRICHED stand-in whose output is split, which is what ENRICHED really is.

    `parts` rows plus a patch per step, and the text names the run, so an assertion can
    tell run 2's output from run 1's -- and from `None`, which is what the repository
    leaves when the reset runs and the write does not (M1 C1).
    """

    async def stage(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        steps = await outputs.list_steps(guide.id)
        return StageOutput(
            rows=[Part(id=_uid("part-1"), guide_id=guide.id, name="cam lock", quantity=4)],
            patches=[
                RowPatch(
                    target=Step, row_id=step.id, fields={"instruction_text": _enriched_text(label)}
                )
                for step in steps
            ],
        )

    return stage


async def _exploding_stage(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
    raise BoomError("the rasterizer gave up")


async def _empty_stage(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
    return StageOutput()


#: A complete set, so the chain can be walked end to end the way the P0-11 worker will.
#: DRAFTED owns no table (it assembles what earlier stages wrote), so its stand-in
#: returns an empty `StageOutput`.
STAGES: Mapping[GuideStatus, StageFn] = {
    GuideStatus.RASTERIZED: _page_stage,
    GuideStatus.LAID_OUT: _region_stage,
    GuideStatus.SEGMENTED: _step_stage,
    GuideStatus.ENRICHED: _part_stage,
    GuideStatus.DRAFTED: _empty_stage,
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
    # M1 S1. The same hazard, in the three tables B-012's fix did not reach. These decide
    # what a stage may delete, what it may insert and which tables that touches, so a
    # single importer's mutation redirects every later `replace` in the process.
    for name, table in (
        ("STAGE_OUTPUT_ROWS", STAGE_OUTPUT_ROWS),
        ("STAGE_OUTPUT_TABLES", STAGE_OUTPUT_TABLES),
        ("_STAGE_OUTPUT_TYPE", _STAGE_OUTPUT_TYPE),
    ):
        assert not isinstance(table, MutableMapping), f"{name} is mutable: {type(table)}"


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


def test_the_summary_omits_a_context_the_author_suppressed() -> None:
    """`raise ... from None` is a decision about what may be published (M1 I1).

    `__suppress_context__` is the only record of it: `__context__` stays populated, so a
    walker that reads `__cause__ or __context__` republishes the exception the author hid
    -- into `Guide.last_error`, which reaches an API response (D-017.4). The inner value
    here is a DSN on purpose: suppression is most often used where the context is the
    thing that must not travel.
    """
    try:
        try:
            raise ValueError("postgresql://u:pw@h/db")
        except ValueError:
            raise BoomError("outer") from None
    except BoomError as outer:
        summary = summarise_failure(outer)
    assert "outer" in summary, summary
    assert "ValueError" not in summary, summary
    assert "pw@h" not in summary, summary


# ---------------------------------------------------------------------------
# SEC1 / SEC2 -- what may be *published*, probed from the threat and not from the
# implementation (L-003). Every message below is a shape `_redact`'s two regexes were
# never written against: a `host:port` tuple is not a URL and not a path, a libpq
# keyword DSN carries no scheme, a UNC path has no drive letter, and SQLAlchemy's and
# pydantic's own `__str__` append the statement, the bound parameters and the offending
# input to any message they are asked for.
# ---------------------------------------------------------------------------


class LookalikeOperationalError(RuntimeError):
    """`str()` shaped exactly as SQLAlchemy's `StatementError.__str__` builds it.

    Reproduced rather than imported so the probe states the threat in full and does not
    move the day SQLAlchemy reformats it. The point is the *shape* a `__str__` is free to
    append, which no denylist can enumerate in advance.
    """


#: Keyed by the author who produces the shape, so a failure names what got through.
HOSTILE_MESSAGES: Mapping[str, str] = {
    "sqlalchemy statement error": (
        "(ConnectionRefusedError) [Errno 111] Connect call failed ('10.1.2.3', 5432)\n"
        "[SQL: INSERT INTO guides (id, source_filename) VALUES ($1, $2)]\n"
        "[parameters: {'source_filename': 'another-uploaders-secret-manual.pdf'}]"
    ),
    "libpq keyword dsn": (
        "connection failed: host=db.internal port=5432 user=stepkit password=hunter2"
    ),
    "unc path": r"\\fileserver\deploy\stepkit\secrets\service-account.json is missing",
    "pydantic validation error": (
        "1 validation error for Step\nordinal\n  Input should be greater than 0 "
        "[type=greater_than, input_value='DROP TABLE guides --', input_type=str]\n"
        "For further information visit https://errors.pydantic.dev/2.9/v/greater_than"
    ),
    "control characters and ansi escapes": (
        "failed\x1b[31m\r\n2026-11-04 INFO forged log line\x00trailing"
    ),
}

#: Every needle is a secret, another uploader's datum, a schema fact, a deployment fact
#: or a terminal-control primitive. None of them may reach an anonymous client.
FORBIDDEN_IN_A_PUBLISHED_FAILURE = (
    "10.1.2.3",
    "5432",
    "INSERT INTO",
    "another-uploaders-secret-manual",
    "hunter2",
    "db.internal",
    "fileserver",
    "service-account",
    "DROP TABLE",
    "input_value",
    "forged log line",
    "\x1b",
    "\r",
    "\n",
    "\x00",
)


@pytest.mark.parametrize("shape", sorted(HOSTILE_MESSAGES))
def test_an_internal_failure_publishes_only_its_type_and_an_error_id(shape: str) -> None:
    """SEC1. The published half is *constructed*, never cleaned (L-003's rule).

    `_redact` is a denylist and this is the fourth time that shape has leaked here. The
    fix is an allowlist: for an exception that does not mark itself user-facing, the only
    things a stranger is told are the class name and an opaque correlation id.

    Red if `publishable_summary` starts returning the whole stored summary, or if the
    headline is built by scrubbing `str(exc)` instead of by ignoring it -- every message
    here is a shape no existing pattern matches.
    """
    caught = _raise_through_a_named_frame(LookalikeOperationalError(HOSTILE_MESSAGES[shape]))

    published = publishable_summary(summarise_failure(caught))

    assert published is not None
    for needle in FORBIDDEN_IN_A_PUBLISHED_FAILURE:
        assert needle not in published, f"{shape}: {needle!r} reached an anonymous client"
    assert published.startswith("LookalikeOperationalError ["), published
    assert "error_id=" in published, published


def test_the_published_failure_carries_no_traceback_frame() -> None:
    """SEC2. Frames stay in the column; they do not reach the route.

    `_describe` emits up to eight `at <basename>:<lineno> in <function>` lines plus the
    chained types, and the trigger is attacker-chosen on an unauthenticated route, which
    makes it a CVE-selection fingerprint. Red if the publication boundary is widened back
    to the stored string.
    """
    caught = _raise_through_a_named_frame(BoomError("the rasterizer gave up"))
    stored = summarise_failure(caught)

    published = publishable_summary(stored)

    assert published is not None
    assert "  at " not in published, published
    assert "_raise_through_a_named_frame" not in published, published
    assert "test_pipeline.py" not in published, published
    # ...and the operator has lost nothing: the column still carries all of it.
    assert "  at " in stored and "test_pipeline.py" in stored, stored


def test_the_stored_summary_still_diagnoses_what_the_published_one_withholds() -> None:
    """The negative control: narrowing publication must not narrow `Guide.last_error`.

    Red if the fix is implemented by making `summarise_failure` itself forget the
    message and the frames -- which would pass every assertion above and destroy the one
    thing an operator reads over the database.
    """
    caught = _raise_through_a_named_frame(
        LookalikeOperationalError(HOSTILE_MESSAGES["sqlalchemy statement error"])
    )

    stored = summarise_failure(caught)

    assert "10.1.2.3" in stored, stored
    assert "INSERT INTO guides" in stored, stored
    assert "_raise_through_a_named_frame" in stored, stored


def test_the_error_id_in_the_published_failure_is_the_one_in_the_stored_summary() -> None:
    """An operator must be able to walk from the id a reporter quotes to the detail.

    Red if the two halves mint ids independently -- the published id would then name
    nothing, which is worse than publishing no id at all.
    """
    stored = summarise_failure(_raise_through_a_named_frame(BoomError("x")))
    published = publishable_summary(stored)

    assert published is not None
    assert published in stored, (published, stored)


def test_two_failures_do_not_share_an_error_id() -> None:
    """Red if the id is a constant or derived only from the exception type."""
    first = publishable_summary(summarise_failure(_raise_through_a_named_frame(BoomError("x"))))
    second = publishable_summary(summarise_failure(_raise_through_a_named_frame(BoomError("x"))))

    assert first != second, first


def test_a_user_facing_failure_publishes_its_own_sentence() -> None:
    """D-021.3's half of the allowlist: the author already decided what may be said.

    Red if the allowlist is written as "publish nothing but the type" -- an uploader
    would then be told `UnprocessablePdf` and nothing about what to do next.
    """

    class RefusalError(Exception):
        user_facing = True

    caught = _raise_through_a_named_frame(
        RefusalError("This file is named like a PDF but does not begin like one.")
    )

    published = publishable_summary(summarise_failure(caught))

    assert published == "This file is named like a PDF but does not begin like one."


def test_a_user_facing_message_is_flattened_to_one_line() -> None:
    """The published half is line one of the stored summary, so it must *be* one line.

    A user-facing message carrying a newline would otherwise push the rest of its own
    sentence into the operator-only region -- and, worse, let an author smuggle a frame
    list into the published half by writing one. Red if the headline is passed through
    unflattened.
    """

    class RefusalError(Exception):
        user_facing = True

    caught = _raise_through_a_named_frame(RefusalError("First line.\n  at secret.py:12 in leak"))

    published = publishable_summary(summarise_failure(caught))

    assert published == "First line. at secret.py:12 in leak"
    assert "\n" not in published


def test_a_user_facing_failure_with_an_empty_message_still_publishes_something() -> None:
    """Red if an empty sentence publishes an empty string: a reader is then told nothing
    and has no id to quote, which is the one state worse than either half."""

    class RefusalError(Exception):
        user_facing = True

    published = publishable_summary(
        summarise_failure(_raise_through_a_named_frame(RefusalError("  ")))
    )

    assert published is not None
    assert published.startswith("RefusalError [")
    assert "error_id=" in published


def test_publishable_summary_of_nothing_is_nothing() -> None:
    """A healthy guide has no `last_error`, and must not acquire one here."""
    assert publishable_summary(None) is None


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

    async def wrote_then_raised(g: Guide, outputs: StageOutputRepository) -> StageOutput:
        await outputs.replace(g.id, GuideStatus.RASTERIZED, StageOutput())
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

    async def huge(g: Guide, outputs: StageOutputRepository) -> StageOutput:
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
    """AC5: the enqueue fails after its own insert, and the stage output rolls back too.

    **What this does not cover, stated plainly (M1 I4).** It was billed as the second
    lost-wakeup shape -- "the status committed without the job" -- and that shape is not
    reachable from here. `run` enqueues *before* it writes the status, so when the enqueue
    raises, the successful status write has not been attempted: the only `set_status` in
    the whole run is the `FAILED` one in the failure transaction. The assertion on `calls`
    pins that ordering, so reordering those two statements turns this test red instead of
    quietly leaving the second shape unprobed. What it does cover, and control 1 does not,
    is the other direction of the same atomicity claim: a stage's rows must not survive an
    enqueue that failed after them.
    """
    guide = await _create_guide(session)

    calls: list[Any] = []
    real_enqueue = PostgresJobQueue.enqueue
    real_status = GuideRepository.set_status

    async def exploding(self: PostgresJobQueue, guide_id: uuid.UUID, stage: GuideStatus) -> Any:
        calls.append("enqueue")
        await real_enqueue(self, guide_id, stage)
        raise BoomError("the enqueue failed after inserting")

    async def recording(
        self: GuideRepository,
        guide_id: uuid.UUID,
        status: GuideStatus,
        *,
        last_error: str | None = None,
    ) -> Guide:
        calls.append(("set_status", status))
        return await real_status(self, guide_id, status, last_error=last_error)

    monkeypatch.setattr(PostgresJobQueue, "enqueue", exploding)
    monkeypatch.setattr(GuideRepository, "set_status", recording)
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
    assert calls == ["enqueue", ("set_status", GuideStatus.FAILED)], (
        "the enqueue no longer precedes the status write, so this probe is not the "
        f"control its docstring describes (M1 I4): {calls}"
    )


@integration
async def test_rerunning_enriched_replaces_the_instruction_text_it_wrote(
    session: AsyncSession,
) -> None:
    """AC4a, D-018. ENRICHED's output is split: `parts` rows *and* text on SEGMENTED's rows.

    Two enrichment runs, each writing a text that names itself, over a SEGMENTED seed that
    names *its* author. Run 2's text is what the steps must hold afterwards, and each value
    the assertion rules out is a distinct defect: `SEGMENTED_SEED` means the enricher never
    wrote, run 1's text means the re-run left a hybrid of two runs (D-007), and `None`
    means the reset ran after the write instead of before it -- which is M1 C1, and which
    the previous version of this probe asserted as the expected result.
    """
    guide = await _create_guide(session)
    async with session.begin():
        await GuideRepository(session).set_status(guide.id, GuideStatus.LAID_OUT)

    await StageRunner(session, STAGES).run(guide.id, GuideStatus.SEGMENTED)
    async with session.begin():
        seeded = await StageOutputRepository(session).list_steps(guide.id)
    assert [step.instruction_text for step in seeded] == [SEGMENTED_SEED] * 2

    first: Mapping[GuideStatus, StageFn] = {
        **STAGES,
        GuideStatus.ENRICHED: _enriching_stage("run 1"),
    }
    await StageRunner(session, first).run(guide.id, GuideStatus.ENRICHED)
    async with session.begin():
        enriched = await StageOutputRepository(session).list_steps(guide.id)
    assert [step.instruction_text for step in enriched] == [_enriched_text("run 1")] * 2, (
        "ENRICHED's own instruction text was cleared by the reset that precedes it"
    )

    second: Mapping[GuideStatus, StageFn] = {
        **STAGES,
        GuideStatus.ENRICHED: _enriching_stage("run 2"),
    }
    await StageRunner(session, second).run(guide.id, GuideStatus.ENRICHED)
    async with session.begin():
        after = await StageOutputRepository(session).list_steps(guide.id)
        parts = await StageOutputRepository(session).list_parts(guide.id)
    assert [step.instruction_text for step in after] == [_enriched_text("run 2")] * 2, (
        "a re-run of ENRICHED left run 1's prose, or no prose at all, beside run 2's parts"
    )
    assert len(parts) == 1
    assert [step.ordinal for step in after] == [1, 2], "the re-run deleted SEGMENTED's rows"


@integration
async def test_an_enriched_run_with_no_patches_leaves_segmenteds_text_alone(
    session: AsyncSession,
) -> None:
    """The reset is driven by the patches, not by the stage label (D-018).

    `_part_stage` writes `parts` and nothing else. An implementation that resets
    `instruction_text` whenever the stage *is* ENRICHED destroys a value this stage never
    claimed to own; one that resets what the patches name leaves it alone.
    """
    guide = await _create_guide(session)
    async with session.begin():
        await GuideRepository(session).set_status(guide.id, GuideStatus.LAID_OUT)
    runner = StageRunner(session, STAGES)
    await runner.run(guide.id, GuideStatus.SEGMENTED)
    await runner.run(guide.id, GuideStatus.ENRICHED)

    async with session.begin():
        steps = await StageOutputRepository(session).list_steps(guide.id)
        parts = await StageOutputRepository(session).list_parts(guide.id)
    assert [step.instruction_text for step in steps] == [SEGMENTED_SEED] * 2
    assert len(parts) == 1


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


# ---------------------------------------------------------------------------
# M1 review findings -- I2, I3 and D-019's rebuild.
# ---------------------------------------------------------------------------


async def _claim_for(session: AsyncSession, queue: PostgresJobQueue) -> Any:
    async with session.begin():
        claimed = await queue.claim("worker-1")
    assert claimed is not None, "nothing was claimable, so the rest of this proves nothing"
    return claimed


@integration
async def test_a_stale_job_fails_the_job_and_leaves_the_guide_untouched(
    session: AsyncSession,
) -> None:
    """D-017.5, the half no probe reached: `IllegalTransition` with a claim in hand (M1 I2).

    Every earlier test that raised this passed `job=None`, so the `fail` call in that
    branch was never executed. It is load-bearing: the queue and the guide disagree, the
    guide is not at fault and must not be marked `FAILED`, and the job *is* at fault and
    must back off rather than be reclaimed every five minutes forever.
    """
    guide = await _create_guide(session)
    queue = PostgresJobQueue(session)
    async with session.begin():
        await enqueue_stage(session, guide.id, FIRST_STAGE)
    claimed = await _claim_for(session, queue)
    # The guide moves on without the job: the claim now names a stage the guide cannot
    # take, which is exactly the shape of a job left behind by a restarted pipeline.
    async with session.begin():
        await GuideRepository(session).set_status(guide.id, GuideStatus.PUBLISHED)

    with pytest.raises(IllegalTransition):
        await StageRunner(session, STAGES).run(guide.id, FIRST_STAGE, job=claimed)

    async with session.begin():
        stored = await GuideRepository(session).get(guide.id)
        jobs = await _rows(session, "jobs")
        pages = await _rows(session, "pages")
    assert stored is not None
    assert stored.status is GuideStatus.PUBLISHED, "a stale job moved a healthy guide"
    assert stored.last_error is None, stored.last_error
    assert pages == [], "a rejected stage wrote output"
    assert len(jobs) == 1
    assert jobs[0]["state"] == JobState.FAILED.value, jobs
    assert jobs[0]["attempts"] == 1, jobs


@integration
async def test_a_permanently_stale_job_reaches_dead_instead_of_being_reclaimed_forever(
    session: AsyncSession,
) -> None:
    """The other half of D-017.5: the backoff those failures feed actually terminates.

    A job whose target the guide can never take is bogus for good. Without the `fail`
    call it would be reclaimed at every visibility timeout for the life of the deployment.
    The clock is injected so the retries are due immediately rather than in real seconds.
    """
    guide = await _create_guide(session)
    moment = [datetime.now(UTC)]

    def clock() -> datetime:
        return moment[0]

    queue = PostgresJobQueue(session, clock=clock)
    async with session.begin():
        await enqueue_stage(session, guide.id, FIRST_STAGE, clock=clock)
    async with session.begin():
        await GuideRepository(session).set_status(guide.id, GuideStatus.PUBLISHED)

    for attempt in range(1, MAX_ATTEMPTS + 1):
        claimed = await _claim_for(session, queue)
        with pytest.raises(IllegalTransition):
            await StageRunner(session, STAGES, clock=clock).run(guide.id, FIRST_STAGE, job=claimed)
        async with session.begin():
            jobs = await _rows(session, "jobs")
        assert jobs[0]["attempts"] == attempt, jobs
        moment[0] += timedelta(minutes=1)

    assert jobs[0]["state"] == JobState.DEAD.value, jobs
    async with session.begin():
        stored = await GuideRepository(session).get(guide.id)
    assert stored is not None
    assert stored.status is GuideStatus.PUBLISHED
    assert stored.last_error is None


@integration
async def test_a_registered_published_stage_cannot_drive_a_drafted_guide(
    session: AsyncSession,
) -> None:
    """M1 I3. `DRAFTED -> PUBLISHED` is a legal transition and an illegal *stage*.

    Validated with `check_transition`, this run passes the gate, then reaches
    `STAGE_SUCCESSOR[PUBLISHED]`, raises `KeyError`, and is caught by the generic handler
    -- which writes a healthy `DRAFTED` guide to `FAILED` for a fault in the caller. The
    method's own docstring promises the opposite.
    """
    guide = await _create_guide(session)
    async with session.begin():
        await GuideRepository(session).set_status(guide.id, GuideStatus.DRAFTED)

    with pytest.raises(IllegalTransition):
        await StageRunner(session, {GuideStatus.PUBLISHED: _empty_stage}).run(
            guide.id, GuideStatus.PUBLISHED
        )

    async with session.begin():
        stored = await GuideRepository(session).get(guide.id)
    assert stored is not None
    assert stored.status is GuideStatus.DRAFTED, "publishing by job marked a healthy guide"
    assert stored.last_error is None, stored.last_error


@integration
async def test_re_running_rasterized_cascades_the_layout_away_and_queues_the_rebuild(
    session: AsyncSession,
) -> None:
    """D-019. The cascade is intended, and the guide is not left in the hole it makes.

    `regions.page_id` is `ON DELETE CASCADE`, so replacing RASTERIZED's pages takes
    LAID_OUT's regions with them -- there is no page identity stable across two
    rasterization runs, so a region kept across one would describe an image that changed.
    What stops that being a silent hole is the successor job this asserts: the guide
    rebuilds from where it was put back to.
    """
    guide = await _create_guide(session)
    runner = StageRunner(session, STAGES)
    await runner.run(guide.id, FIRST_STAGE)
    await runner.run(guide.id, GuideStatus.LAID_OUT)
    async with session.begin():
        assert len(await StageOutputRepository(session).list_regions(guide.id)) == 3

    # Through FAILED, because a backwards re-run is not in the transition table
    # (D-017's own consequence) and `FAILED -> RASTERIZED` is the edge D-019 names.
    async with session.begin():
        await GuideRepository(session).set_status(guide.id, GuideStatus.FAILED)
    await runner.run(guide.id, FIRST_STAGE)

    async with session.begin():
        outputs = StageOutputRepository(session)
        pages = await outputs.list_pages(guide.id)
        regions = await outputs.list_regions(guide.id)
        pending = [
            job["stage"] for job in await _rows(session, "jobs") if job["state"] == "pending"
        ]
    assert len(pages) == 3, "the re-run did not rewrite its own output"
    assert regions == [], "the cascade D-019 declares intended did not happen"
    assert GuideStatus.LAID_OUT.value in pending, (
        "RASTERIZED was re-run and nothing is queued to rebuild the layout it destroyed"
    )


async def _drain(session: AsyncSession, runner: StageRunner) -> None:
    """Claim and run until nothing is due, exactly as the P0-11 worker will."""
    queue = PostgresJobQueue(session)
    for _ in range(len(STAGE_TARGETS) + 1):
        async with session.begin():
            claimed = await queue.claim("worker-1")
        if claimed is None:
            return
        await runner.run(claimed.guide_id, claimed.stage, job=claimed)
    raise AssertionError("the queue never drained; the successor chain is looping")


@integration
async def test_a_rebuilt_guide_walks_back_to_where_it_was(session: AsyncSession) -> None:
    """D-019's promise end to end: a re-run invalidates downstream, and the guide rebuilds.

    The chain is re-enqueued one hop per run, because each stage queues its own successor.
    Enqueuing the whole chain up front was rejected in `runner.py`: the far jobs are not
    legal targets yet, so they would fail and reach `DEAD` before the near ones ran --
    which is the hole D-019 exists to close, reintroduced by the eager fix.
    """
    guide = await _create_guide(session)
    runner = StageRunner(session, STAGES)
    await runner.run(guide.id, FIRST_STAGE)
    await _drain(session, runner)
    async with session.begin():
        built = await GuideRepository(session).get(guide.id)
        first_regions = await StageOutputRepository(session).list_regions(guide.id)
    assert built is not None
    assert built.status is GuideStatus.DRAFTED, "the first pass never reached DRAFTED"
    assert len(first_regions) == 3

    # A failure somewhere, then an operator re-running the pipeline from the top: the
    # `FAILED -> RASTERIZED` edge D-019 names as the way the cascade is reached.
    async with session.begin():
        await GuideRepository(session).set_status(guide.id, GuideStatus.FAILED)
    await runner.run(guide.id, FIRST_STAGE)
    async with session.begin():
        assert await StageOutputRepository(session).list_regions(guide.id) == []
    await _drain(session, runner)

    async with session.begin():
        outputs = StageOutputRepository(session)
        stored = await GuideRepository(session).get(guide.id)
        regions = await outputs.list_regions(guide.id)
        steps = await outputs.list_steps(guide.id)
        parts = await outputs.list_parts(guide.id)
    assert stored is not None
    assert stored.status is GuideStatus.DRAFTED, "the chain stalled short of where it was"
    assert len(regions) == 3
    assert len(steps) == 2
    assert len(parts) == 1
