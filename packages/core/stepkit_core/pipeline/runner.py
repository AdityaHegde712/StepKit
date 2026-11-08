"""The stage runner: one transaction per stage, and the only thing in the system that commits.

**The transaction boundary is this module and nowhere else (D-015.5, D-016.1).**
`GuideRepository`, `StageOutputRepository` and `PostgresJobQueue` are all constructed with
the *same* `AsyncSession` and none of them commits. `run` owns a single
`async with self._session.begin()`, so the stage's output rows, the status write and the
insert of the next stage's job share one fate. That is the whole content of AC5: without
it there is a window where the output is committed and nothing is queued to continue --
a lost wakeup, which is silent, which is why the session is built with `autobegin=False`
so a statement emitted outside the block raises instead of opening a transaction nobody
commits.

**The failure path needs a second transaction, and that is not a loophole.** AC4 asks for
two things that cannot share one transaction: the failing stage's partial writes must be
rolled back, and `FAILED` plus `last_error` must be durable. Rolling back is what discards
the first; the status write therefore happens in a transaction opened after the rollback.
Nothing else is written there, so there is no window: either the stage committed in full,
or it committed nothing and the guide says so.

**Where `error` actually goes (P0-05's first handoff).** `JobQueue.fail(job, error)`
accepts `error` and discards it -- the `jobs` table has no column for it, by design. Its
sink is `Guide.last_error`, which this module writes, and which caps at 2000 characters
under `extra="forbid"` (D-014.3). `summarise_failure` below is what makes that safe: a
`repr(exc)` would be rejected by the column on any real traceback, and would be a secret
leak before it ever got that far.
"""

from __future__ import annotations

import logging
import re
import traceback
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from pathlib import PurePath
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_core.clock import utc_now
from stepkit_core.domain import Guide, GuideStatus
from stepkit_core.errors import is_user_facing
from stepkit_core.pipeline.stages import STAGE_SUCCESSOR
from stepkit_core.pipeline.transitions import IllegalTransition, check_job_target
from stepkit_core.ports import JobRecord
from stepkit_core.store.models import STAGE_OUTPUT_ROWS
from stepkit_core.store.queue import PostgresJobQueue
from stepkit_core.store.repositories import (
    GuideNotFoundError,
    GuideRepository,
    StageOutput,
    StageOutputRepository,
)

__all__ = [
    "StageFailed",
    "StageFn",
    "StageRunner",
    "enqueue_stage",
    "publishable_summary",
    "summarise_failure",
]

#: One stage implementation. The repository is passed in rather than captured so a stage
#: can read what the stages before it wrote (P0-09 assembles from exactly that), while
#: still writing only through the runner -- which is what keeps D-007's replace-and-insert
#: inside the runner's transaction instead of in each stage's hands.
#:
#: A stage *returns* its whole output and writes none of it (D-018). One `StageOutput`
#: carries both halves -- new rows, and fields patched onto rows an earlier stage made --
#: because a bare row sequence has no slot for the second, which is what made ENRICHED
#: unable to succeed (M1 C1).
type StageFn = Callable[[Guide, StageOutputRepository], Awaitable[StageOutput]]

#: Mirrors `Guide.last_error`'s `max_length` (D-014.3). Not imported, because the domain
#: states it as a `Field` constraint rather than a constant; the test asserts a real
#: `Guide` accepts what this function produces, so the two cannot drift silently.
logger = logging.getLogger(__name__)

LAST_ERROR_LIMIT: Final = 2000
TRUNCATION_MARKER: Final = " ... [truncated]"
#: Per-exception message budget, so a stage that raises with a 50 KB payload cannot push
#: the traceback frames -- the part that says *where* -- out of the column.
MESSAGE_LIMIT: Final = 400
#: Deepest frames only: the top of a worker stack is the poll loop every time.
MAX_FRAMES: Final = 8
#: `__cause__`/`__context__` depth. Three is the whole of "stage -> adapter -> driver".
MAX_CHAIN: Final = 3
REDACTED: Final = "[redacted]"
#: Length of the opaque correlation id published in place of an internal failure's
#: detail. 48 bits of hex: wide enough that two live failures do not collide, short
#: enough that a reporter can read it off a screen and quote it.
ERROR_ID_LENGTH: Final = 12

# Anything with a scheme goes first and whole: a DSN is the likeliest secret on this path
# (`postgresql+asyncpg://user:password@host/db`), and redacting only the credentials would
# still publish the host. Ordered before the path patterns so a URL's path is not
# rewritten into something the URL rule no longer matches.
_URL = re.compile(r"[a-z][a-z0-9+.\-]*://\S+", re.IGNORECASE)
# `C:\Users\...` or `C:/Users/...`. Absolute paths say where this process lives, which is
# deployment detail a review UI has no business rendering (M1 SEC).
_WINDOWS_PATH = re.compile(r"[A-Za-z]:[\\/][^\s'\"]*")
# Absolute POSIX paths. Anchored on a non-word character so `and/or` is left alone.
_POSIX_PATH = re.compile(r"(?<![\w.~])/[\w.\-]+(?:/[\w.\-]+)+")


# Suffix-free for the same reason as `IllegalTransition`, and to match it: the two
# exceptions this package raises read as a pair at every call site.
class StageFailed(RuntimeError):  # noqa: N818
    """A stage raised. The guide is now `FAILED` and carries `summary` in `last_error`.

    Raised rather than returned: a worker that cannot tell success from failure will
    acknowledge a job that did nothing. The original exception is the `__cause__`, so a
    log handler still has the untruncated, unredacted detail -- `summary` is what is safe
    to *persist* and render, not what is safe to log locally.
    """

    def __init__(self, guide_id: uuid.UUID, stage: GuideStatus, summary: str) -> None:
        self.guide_id = guide_id
        self.stage = stage
        self.summary = summary
        super().__init__(f"{stage.value} failed for guide {guide_id}: {summary}")


def _redact(message: str) -> str:
    """Strip the two things an exception message leaks here: DSNs and absolute paths."""
    for pattern in (_URL, _WINDOWS_PATH, _POSIX_PATH):
        message = pattern.sub(REDACTED, message)
    return message


def _clip(text: str, limit: int) -> str:
    return (
        text if len(text) <= limit else text[: limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER
    )


def _describe(exc: BaseException) -> str:
    """One exception as `Type: message` plus its deepest frames, basenames only.

    AC4 asks for the traceback and D-014.3 forbids `repr(exc)`; the reconciliation is that
    a frame's *file name* and line are what make a failure diagnosable, while its absolute
    directory is only ever deployment detail. `PurePath(...).name` is the whole of it.
    """
    lines = [f"{type(exc).__name__}: {_clip(_redact(str(exc)), MESSAGE_LIMIT)}"]
    frames = traceback.extract_tb(exc.__traceback__)[-MAX_FRAMES:]
    lines += [
        f"  at {PurePath(frame.filename).name}:{frame.lineno} in {frame.name}" for frame in frames
    ]
    return "\n".join(lines)


def _single_line(text: str) -> str:
    """Whitespace, including CR, LF, NUL-adjacent control runs and tabs, collapsed to spaces.

    The headline is line one of the stored summary, so it has to *be* one line. Without
    this, a user-facing message carrying a newline would push half its own sentence into
    the operator-only region -- and would let an author smuggle anything at all into the
    published half by writing a newline in front of it.
    """
    return " ".join(text.split())


def _headline(exc: BaseException) -> str:
    """The one line of a failure that may reach an anonymous client. An allowlist.

    **Constructed from fields chosen here, never cleaned from `str(exc)`** -- which is
    the correction L-003 records, applied to the component L-003 is about. `_redact`
    strips URL schemes and absolute paths and nothing else, so a `host:port` tuple, a
    libpq keyword DSN, a UNC path, SQLAlchemy's `[SQL:]`/`[parameters:]` tail and
    pydantic's `input_value=` all walk straight through it -- and `runner` persists the
    result for *any* `Exception`, on a path an unauthenticated route publishes.

    So there are exactly two cases:

    * the exception marks itself user-facing (`stepkit_core.errors`, D-021.3), meaning
      its author has already decided the message is the whole of what a reader should be
      told -- publish that sentence;
    * anything else -- publish the class name and an opaque `error_id`, and nothing the
      exception had any hand in writing. The full summary is stored and logged against
      that id, so an operator handed the id by a reporter can still find the failure.

    Adding `[SQL:]` and `[parameters:]` strippers instead was rejected outright: that is
    another denylist, and the next exception class's `__str__` is always one nobody has
    imagined yet.
    """
    if is_user_facing(exc):
        message = _single_line(_clip(_redact(str(exc)), MESSAGE_LIMIT))
        if message:
            return message
        # An empty user-facing sentence tells a reader nothing *and* leaves them no id
        # to quote, which is the one state worse than either half.
    return f"{type(exc).__name__} [error_id={uuid.uuid4().hex[:ERROR_ID_LENGTH]}]"


def summarise_failure(exc: BaseException) -> str:
    """A sanitised, bounded account of `exc` for `Guide.last_error` (AC4, D-014.3).

    **Line one is the headline, and it is the only line fit to publish (SEC1/SEC2).**
    `_headline` constructs it from fields chosen here -- the author's own sentence for a
    user-facing exception, otherwise the class name and an opaque `error_id`. Everything
    below it is for an operator reading `Guide.last_error` over the database or reading
    the log line the runner writes against that same id, and `publishable_summary` is
    what the HTTP edge projects out of the column. Keeping the detail *stored* and
    narrowing what is *published* is deliberate: the alternative loses the diagnosis to
    gain nothing, since the column is not the thing an anonymous caller reads.

    Guarantees, each of which has its own probe in `test_pipeline.py`:

    * names the exception type, its message and the function that raised;
    * carries the chained cause, because a stage's real reason is usually one
      `raise ... from` down -- **unless the exception marks itself user-facing**
      (`stepkit_core.errors`), in which case its own message is the whole of what a
      reader should be told and the walk stops there. An adapter that wraps a parser
      has the parser's type, version-specific frames and internal codes one `__cause__`
      down, and this column reaches an unauthenticated viewer; that is a fingerprinting
      primitive, not a diagnosis. `__cause__` is untouched, so a local log handler still
      sees everything;
    * contains no connection string and no absolute filesystem path;
    * fits `Guide.last_error`, proven by assigning the result to a real `Guide` rather
      than by measuring the string -- a truncation error there is the signal that
      somebody wrote `repr(exc)` instead of calling this.
    """
    described: list[str] = [_headline(exc)]
    seen: set[int] = set()
    current: BaseException | None = exc
    chained = 0
    while current is not None and chained < MAX_CHAIN and id(current) not in seen:
        seen.add(id(current))
        prefix = "" if chained == 0 else "caused by "
        chained += 1
        described.append(prefix + _describe(current))
        # The author of a user-facing exception has already decided what this failure is
        # permitted to say. Anything below it is the implementation it was raised to hide.
        if is_user_facing(current):
            break
        # `__suppress_context__` is the author's statement that the context must not
        # travel -- `raise X from None` leaves `__context__` populated, so reading it
        # unconditionally republishes exactly the exception that was hidden, into a
        # column that reaches an API response (D-017.4, M1 I1).
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return _clip("\n".join(described), LAST_ERROR_LIMIT)


def publishable_summary(stored: str | None) -> str | None:
    """The part of a stored `Guide.last_error` an anonymous client may be shown (SEC1/SEC2).

    The headline `summarise_failure` *constructed* is the first line of what it stored,
    so the projection is a line split and never a pattern pass. That is the whole point:
    a second regex over the rest of the column would be a fourth denylist on the value
    three denylists have already leaked (L-003), and it would be guessing at a string
    whose author is an exception class nobody here has seen.

    Returns `None` for a guide that has not failed, so a healthy guide cannot acquire an
    error here.
    """
    if stored is None:
        return None
    return stored.split("\n", 1)[0].strip() or None


#: `[error_id=<hex>]`, exactly as `_headline` writes it. Read rather than re-minted: the
#: id a reporter quotes is the one in the stored column, so anything that wants to join
#: to it has to take it from there.
_ERROR_ID = re.compile(rf"\[error_id=([0-9a-f]{{{ERROR_ID_LENGTH}}})\]")


def error_id_of(summary: str) -> str | None:
    """The opaque id in a stored summary's headline, or `None` if it carries none.

    A user-facing failure publishes its author's sentence and mints no id, because there
    is nothing withheld for an operator to look up. Everything else gets one, and this is
    how the log line that carries the stack quotes the same id the API published.
    """
    found = _ERROR_ID.search(summary.split("\n", 1)[0])
    return found.group(1) if found else None


async def _checked_enqueue(
    queue: PostgresJobQueue, current: GuideStatus, guide_id: uuid.UUID, stage: GuideStatus
) -> JobRecord:
    """The only call site of `JobQueue.enqueue` in the project (AC1a)."""
    check_job_target(current, stage)
    return await queue.enqueue(guide_id, stage)


async def enqueue_stage(
    session: AsyncSession,
    guide_id: uuid.UUID,
    stage: GuideStatus,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> JobRecord:
    """Queue `stage` for a guide, validated against the guide's current status (AC1a).

    Joins the caller's transaction and does not commit, for the same reason the queue does
    not: the API handler that creates a guide and enqueues its first stage must be able to
    make both land together, or an upload can be accepted and never processed.
    """
    guide = await GuideRepository(session).get(guide_id)
    if guide is None:
        raise GuideNotFoundError(str(guide_id))
    return await _checked_enqueue(
        PostgresJobQueue(session, clock=clock), guide.status, guide_id, stage
    )


class StageRunner:
    """Runs one stage for one guide, and owns the transaction that makes it durable.

    Constructed with a mapping of stage implementations rather than discovering them: the
    worker (P0-11) and the tests build it with what they have, which keeps every stage
    trivially fakeable and keeps D-008's "no registries" honest.
    """

    def __init__(
        self,
        session: AsyncSession,
        stages: Mapping[GuideStatus, StageFn],
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._session = session
        self._stages = stages
        self._guides = GuideRepository(session)
        self._outputs = StageOutputRepository(session)
        self._queue = PostgresJobQueue(session, clock=clock)

    async def run(
        self, guide_id: uuid.UUID, stage: GuideStatus, *, job: JobRecord | None = None
    ) -> Guide:
        """Run `stage` for `guide_id` and return the guide at its new status.

        Idempotent per `(guide_id, stage)` (AC3, D-007): the stage's rows are replaced
        wholesale and the transition into a status the guide already holds is legal, so a
        second run reproduces the first run's rows byte for byte. That second run is not
        hypothetical -- `complete` is fenced on `(claimed_by, claimed_at)`, so a worker
        that overran the visibility timeout silently completes nothing and the job is
        handed to someone else (`transitions.py`).

        `job` is the claim this run is servicing, if there is one. Passing it is how
        `complete`/`fail` land in the same transaction as the output, which `ports/queue.py`
        requires and no signature there can express. It defaults to `None` so the call in
        AC3 -- `run(guide_id, stage)` -- stays exactly that.

        Raises `IllegalTransition` if the guide cannot take this stage, `LookupError` if
        the guide or the stage implementation is missing, and `StageFailed` if the stage
        itself raised. The first two write nothing: a stale job naming the wrong stage, or
        a worker built without an implementation, is a fault in the caller, and marking a
        healthy guide `FAILED` for it would destroy the thing it is reporting on.
        """
        if job is not None and (job.guide_id != guide_id or job.stage is not stage):
            raise ValueError(
                f"job {job.id} targets {job.stage.value} for guide {job.guide_id}, "
                f"which does not match run({guide_id}, {stage.value})"
            )
        stage_fn = self._stages.get(stage)
        if stage_fn is None:
            raise LookupError(f"no implementation registered for stage {stage.value}")

        try:
            async with self._session.begin():
                guide = await self._guides.get(guide_id)
                if guide is None:
                    raise GuideNotFoundError(str(guide_id))
                # `check_job_target`, not `check_transition` (M1 I3). `DRAFTED ->
                # PUBLISHED` is a legal *transition* and an illegal *stage*: publishing
                # is a human approval (D-017.2). Validated with the narrower of the two,
                # a registered PUBLISHED stage would pass here, miss `STAGE_SUCCESSOR`
                # with a `KeyError`, and drive a healthy DRAFTED guide to FAILED -- the
                # opposite of what this method's own docstring promises.
                check_job_target(guide.status, stage)

                output = await stage_fn(guide, self._outputs)
                if stage in STAGE_OUTPUT_ROWS:
                    await self._outputs.replace(guide_id, stage, output)
                elif output.rows or output.patches:
                    raise ValueError(
                        f"{stage.value} owns no table, so the {len(output.rows)} rows and "
                        f"{len(output.patches)} patches it returned would be dropped silently"
                    )

                # Before the status write, deliberately. Either ordering is atomic, but
                # this one makes the AC5 negative control able to fail: a test that breaks
                # the status write can then observe whether the job insert survived. The
                # ordering is pinned by `test_nothing_commits_when_the_enqueue_explodes`,
                # which records the two calls and asserts the enqueue came first.
                #
                # **This is also the D-019 rebuild.** A re-run invalidates everything
                # downstream of it -- replacing RASTERIZED's pages cascades LAID_OUT's
                # regions away -- so the guide must not be left with a hole its status
                # does not advertise. Enqueuing the successor is what rebuilds it, and it
                # rebuilds the whole chain, one hop per run: each stage enqueues its own
                # successor on the way through, and a guide that was at DRAFTED walks back
                # up to DRAFTED unattended.
                #
                # Enqueuing the rest of the chain here instead was rejected. `STAGE_
                # SUCCESSOR` gives the walk, but the jobs it would produce are not legal
                # targets yet: a SEGMENTED job claimed while the guide is still at
                # RASTERIZED raises `IllegalTransition`, which fails the job, and
                # `MAX_ATTEMPTS` is 3 with a ten-second ceiling on the backoff -- so the
                # far end of the chain reaches `DEAD` before the near end has run, and
                # the guide stalls short of where it was. That is the hole D-019 exists
                # to close, reintroduced by the eager version of its own fix.
                successor = STAGE_SUCCESSOR[stage]
                if successor is not None:
                    await _checked_enqueue(self._queue, stage, guide_id, successor)

                # `last_error` is written as None, clearing whatever a previous failure
                # left (see `GuideRepository.set_status`).
                advanced = await self._guides.set_status(guide_id, stage)
                if job is not None:
                    await self._queue.complete(job)
                return advanced
        except (IllegalTransition, GuideNotFoundError) as exc:
            if job is not None:
                # The guide is not at fault, so it is left alone; the job is, so it backs
                # off and eventually reaches DEAD instead of being reclaimed forever.
                async with self._session.begin():
                    await self._queue.fail(job, summarise_failure(exc))
            raise
        except Exception as exc:
            summary = summarise_failure(exc)
            # The whole summary, against the `error_id` its first line carries, so the
            # detail SEC1 stopped publishing is still one search away for an operator.
            # `exc_info` as well, because the log sink is local and loses nothing.
            #
            # **The correlation keys are passed explicitly, and this is the line that
            # most needs them.** `JsonFormatter` emits `guide_id`, `stage`, `job_id` and
            # `duration_ms` on every record, filling each from `getattr(record, key,
            # None)` -- so a call site that passes none of them satisfies P0-11 AC4's
            # shape with four nulls. That was true here: the one line in the project
            # carrying the exception chain and the `error_id` a reporter quotes was the
            # one line nothing could be joined to. `error_id` is read out of the stored
            # summary rather than minted again, so the id in the log, the id in
            # `guides.last_error` and the id in the API response are one value.
            logger.error(
                "stage %s failed for guide %s: %s",
                stage.value,
                guide_id,
                summary,
                exc_info=exc,
                extra={
                    "guide_id": guide_id,
                    "stage": stage.value,
                    "job_id": None if job is None else job.id,
                    "error_id": error_id_of(summary),
                },
            )
            # A second transaction on purpose: the first one rolled back, which is what
            # leaves the previous stage's output intact (AC4). See the module docstring.
            async with self._session.begin():
                await self._guides.set_status(guide_id, GuideStatus.FAILED, last_error=summary)
                if job is not None:
                    await self._queue.fail(job, summary)
            raise StageFailed(guide_id, stage, summary) from exc
