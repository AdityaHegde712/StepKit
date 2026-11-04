"""Behavioural contract for the ports layer (task P0-03).

`ports/` is the one package in the project that defines no behaviour at all -- no
function body, no method body, no class that does anything when you call it. The
AC4 guards below hold it to that, and the comment above them states the one shape
they do not reach. Everything here is a declaration: a `typing.Protocol` naming a
seam, or a frozen value object that crosses one. D-008 forbids the usual drift -- a registry,
an ABC with a half-implemented template method, a "convenience" base class -- and
that drift is cheap to add and invisible in review, so it is asserted here instead.

The AC4 census tests (`test_no_port_module_defines_*`) are the load-bearing ones.
They are written against the *source* of every module under `ports/`, not against
an allowlist of names, so a concrete class added in six months fails them without
anyone remembering to update this file.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import types
import typing
import uuid
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from stepkit_core import ports as ports_package
from stepkit_core.domain import GuideStatus, Region
from stepkit_core.ports import (
    BlobRef,
    BlobStore,
    Ingestor,
    JobQueue,
    JobRecord,
    JobState,
    LayoutAnalyzer,
    PartExtractor,
    StepEnricher,
    StepSegmenter,
    VlmClient,
)

# ---------------------------------------------------------------------------
# The census. Every Protocol the package exports, and the subset of them that
# PLAN.md 2.2 calls a pipeline *stage* -- those are the ones AC1 holds to a
# single primary method. `BlobStore` and `JobQueue` are infrastructure seams and
# are pinned method-by-method instead (AC2, AC3).
# ---------------------------------------------------------------------------

STAGE_PROTOCOLS: list[type] = [
    Ingestor,
    LayoutAnalyzer,
    StepSegmenter,
    PartExtractor,
    StepEnricher,
    VlmClient,
]
INFRASTRUCTURE_PROTOCOLS: list[type] = [BlobStore, JobQueue]
ALL_PROTOCOLS: list[type] = [*STAGE_PROTOCOLS, *INFRASTRUCTURE_PROTOCOLS]

PROTOCOL_IDS = [proto.__name__ for proto in ALL_PROTOCOLS]
STAGE_IDS = [proto.__name__ for proto in STAGE_PROTOCOLS]

PORTS_ROOT = Path(ports_package.__file__ or "").parent

# A port method may mention these and nothing else: the standard library's plain
# types, the domain vocabulary, and the two value objects ports itself defines.
# Anything else -- `AsyncSession`, `asyncpg.Record`, a SQLAlchemy `Row` -- is the
# leak AC3 exists to stop.
ALLOWED_ANNOTATION_MODULES = frozenset(
    {
        "builtins",
        "typing",
        "types",
        "collections.abc",
        "uuid",
        "datetime",
        "enum",
    }
)
ALLOWED_ANNOTATION_PACKAGES = ("stepkit_core.domain", "stepkit_core.ports")

# Modules a declaration-only layer has no business importing. `ports/` sits one
# ring outside the domain, so it may import `stepkit_core.domain` -- and nothing
# the domain itself is barred from, or the guard on the domain is pointless.
FRAMEWORKS_FORBIDDEN_IN_PORTS = frozenset(
    {
        "sqlalchemy",
        "fastapi",
        "alembic",
        "asyncpg",
        "psycopg",
        "psycopg2",
        "starlette",
        "fitz",
        # The hosted-VLM (D-005) and R2 (D-011) paths are where this list is
        # next tested: both are adapters, and neither may surface at the seam.
        "boto3",
        "botocore",
        "httpx",
    }
)


def port_modules() -> list[Path]:
    """Every source file under `ports/`, so a new one is covered without edits here."""
    return sorted(PORTS_ROOT.rglob("*.py"))


MODULE_IDS = [str(path.relative_to(PORTS_ROOT)) for path in port_modules()]
MODULE_CASES = list(zip(MODULE_IDS, port_modules(), strict=True))


def module_name_for(path: Path) -> str:
    """Dotted name for a file under `ports/`; `__init__.py` is the package itself."""
    if path.stem == "__init__":
        return "stepkit_core.ports"
    return f"stepkit_core.ports.{path.stem}"


def discovered_protocols() -> dict[str, type]:
    """Every Protocol actually defined under `ports/`, found by import, not by hand.

    Keyed on the defining module, so a Protocol re-exported by `__init__.py` is
    counted once at its source. This is what makes the hand-written census above
    checkable: reading `vars(ports_package)` instead would be blind to a new module
    that nobody remembered to re-export -- which is the same module that would also
    have slipped every AC1 test, since all of them parametrize over the census.
    """
    found: dict[str, type] = {}
    for path in port_modules():
        dotted = module_name_for(path)
        for name, obj in vars(importlib.import_module(dotted)).items():
            if (
                isinstance(obj, type)
                and getattr(obj, "_is_protocol", False)
                and obj.__module__ == dotted
                and name != "Protocol"
            ):
                found[name] = obj
    return found


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def base_name(node: ast.expr) -> str:
    """Last component of a base-class expression: `Protocol`, `typing.Protocol` -> both."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return base_name(node.value)
    return ""


def is_declaration_only(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when the body is an optional docstring followed by exactly `...`.

    This is the precise statement of "no runtime implementation". `pass` fails it,
    and so does the far more plausible mistake, `raise NotImplementedError`: both
    are bodies a caller can execute, and the second one silently turns a structural
    seam into an inheritance-flavoured ABC.
    """
    body = list(fn.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    return (
        len(body) == 1
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and body[0].value.value is Ellipsis
    )


def public_methods(proto: type) -> dict[str, Callable[..., Any]]:
    """Methods the Protocol itself declares, excluding dunders and private helpers."""
    return {
        name: member
        for name, member in vars(proto).items()
        if not name.startswith("_") and inspect.isfunction(member)
    }


def leaf_types(annotation: Any) -> Iterator[Any]:
    """Flatten `Sequence[Page] | None` to `Sequence`, `Page`, `NoneType`."""
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is None and not args:
        yield annotation
        return
    if origin is not None and origin is not types.UnionType and origin is not typing.Union:
        yield origin
    for arg in args:
        yield from leaf_types(arg)


def annotation_is_allowed(leaf: Any) -> bool:
    module: str | None = getattr(leaf, "__module__", None)
    if module is None:
        return True  # `None`, literals, and typing specials carry no module.
    if module in ALLOWED_ANNOTATION_MODULES:
        return True
    return module.startswith(ALLOWED_ANNOTATION_PACKAGES)


# ---------------------------------------------------------------------------
# AC1 -- shape of every Protocol
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("proto", ALL_PROTOCOLS, ids=PROTOCOL_IDS)
def test_every_protocol_is_runtime_checkable(proto: type) -> None:
    """AC1. Without the decorator, `isinstance(adapter, Port)` raises at run time.

    P0-08 AC1 asserts exactly that for the two walking-skeleton adapters, so the
    decorator is a contract this task owes a later one, not decoration.
    """
    assert getattr(proto, "_is_runtime_protocol", False), (
        f"{proto.__name__} is a Protocol but not @runtime_checkable; "
        "isinstance() against it will raise TypeError."
    )


@pytest.mark.parametrize("proto", STAGE_PROTOCOLS, ids=STAGE_IDS)
def test_stage_protocol_declares_exactly_one_primary_method(proto: type) -> None:
    """AC1. One seam, one verb. A second method is where a stage grows a lifecycle."""
    names = sorted(public_methods(proto))
    assert len(names) == 1, f"{proto.__name__} should declare one primary method, found {names}"


@pytest.mark.parametrize("proto", ALL_PROTOCOLS, ids=PROTOCOL_IDS)
def test_protocol_methods_are_typed_against_domain_and_plain_types_only(proto: type) -> None:
    """AC1 and AC3. No infrastructure type may appear in a port signature."""
    offenders: list[str] = []
    for name, method in public_methods(proto).items():
        hints = typing.get_type_hints(method)
        for where, annotation in hints.items():
            for leaf in leaf_types(annotation):
                if not annotation_is_allowed(leaf):
                    offenders.append(f"{proto.__name__}.{name}({where}) -> {leaf!r}")
    assert not offenders, f"Infrastructure types leaked into port signatures: {offenders}"


@pytest.mark.parametrize("proto", ALL_PROTOCOLS, ids=PROTOCOL_IDS)
def test_protocol_methods_are_fully_annotated(proto: type) -> None:
    """A seam with a missing annotation is a seam mypy cannot hold anyone to."""
    for name, method in public_methods(proto).items():
        signature = inspect.signature(method)
        missing = [
            parameter.name
            for parameter in signature.parameters.values()
            if parameter.name != "self" and parameter.annotation is inspect.Parameter.empty
        ]
        assert not missing, f"{proto.__name__}.{name} has unannotated parameters {missing}"
        assert signature.return_annotation is not inspect.Signature.empty, (
            f"{proto.__name__}.{name} has no return annotation"
        )


@pytest.mark.parametrize("proto", ALL_PROTOCOLS, ids=PROTOCOL_IDS)
def test_protocol_methods_take_no_kwargs_escape_hatch(proto: type) -> None:
    """D-008 names "flexible kwargs dicts" as forbidden; a `**kwargs` port is untyped."""
    for name, method in public_methods(proto).items():
        kinds = [p.kind for p in inspect.signature(method).parameters.values()]
        assert inspect.Parameter.VAR_KEYWORD not in kinds, (
            f"{proto.__name__}.{name} accepts **kwargs, which defeats the typed seam (D-008)."
        )


# ---------------------------------------------------------------------------
# Async discipline. Every method that moves bytes, talks to a database, or runs
# inference is `async def`; the pipeline is asyncio end to end (FastAPI + async
# SQLAlchemy) and a sync port would block the event loop for the whole stage.
# ---------------------------------------------------------------------------

SYNC_BY_DESIGN = {("BlobStore", "url")}


@pytest.mark.parametrize("proto", ALL_PROTOCOLS, ids=PROTOCOL_IDS)
def test_io_bound_port_methods_are_coroutines(proto: type) -> None:
    for name, method in public_methods(proto).items():
        if (proto.__name__, name) in SYNC_BY_DESIGN:
            assert not inspect.iscoroutinefunction(method), (
                f"{proto.__name__}.{name} derives an address and performs no I/O; "
                "making it a coroutine spreads `await` for nothing."
            )
            continue
        assert inspect.iscoroutinefunction(method), (
            f"{proto.__name__}.{name} is I/O-bound and must be `async def`; "
            "a sync implementation blocks the worker's event loop for the whole stage."
        )


# ---------------------------------------------------------------------------
# AC2 -- BlobStore
# ---------------------------------------------------------------------------


def test_blobstore_declares_exactly_put_get_and_url() -> None:
    assert sorted(public_methods(BlobStore)) == ["get", "put", "url"]


def test_blobstore_put_takes_bytes_and_content_type_and_returns_a_ref() -> None:
    """AC2 and D-011: the caller supplies content, never a key.

    This is the whole of content-addressing at the port level. A `put(key, data)`
    signature would let two stages write different bytes under the same name, which
    is precisely what D-007 re-runs would do.
    """
    signature = inspect.signature(BlobStore.put, eval_str=True)
    parameters = [p for name, p in signature.parameters.items() if name != "self"]
    assert [(p.name, p.annotation) for p in parameters] == [
        ("data", bytes),
        ("content_type", str),
    ]
    assert signature.return_annotation is BlobRef


@pytest.mark.parametrize(("method", "expected_return"), [("get", bytes), ("url", str)])
def test_blobstore_reads_are_keyed_by_ref(method: str, expected_return: type) -> None:
    signature = inspect.signature(getattr(BlobStore, method), eval_str=True)
    parameters = [p for name, p in signature.parameters.items() if name != "self"]
    assert [(p.name, p.annotation) for p in parameters] == [("ref", BlobRef)]
    assert signature.return_annotation is expected_return


def test_blob_ref_rejects_a_caller_chosen_key() -> None:
    """D-011. The key is a digest of the content, so a human-readable name is a bug.

    Without this constraint "content-addressed" is a comment, and the first adapter
    that writes `pages/3.png` satisfies the Protocol perfectly.
    """
    with pytest.raises(ValidationError):
        BlobRef(key="pages/3.png", content_type="image/png")


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "ABC" + "0" * 61,
        "0" * 63,
        "0" * 65,
        "z" * 64,
        # No live bug today -- pydantic's Rust engine anchors `$` at end of string.
        # Pinned because under `regex_engine="python-re"` `$` also matches before a
        # trailing newline, and this key becomes a filename containing a newline
        # the moment LocalBlobStore joins it to a path (P0-07).
        "a" * 64 + chr(10),
    ],
)
def test_blob_ref_key_must_be_a_lowercase_sha256_digest(bad_key: str) -> None:
    with pytest.raises(ValidationError):
        BlobRef(key=bad_key, content_type="image/png")


def test_blob_ref_accepts_a_sha256_digest() -> None:
    ref = BlobRef(key="a" * 64, content_type="image/png")
    assert ref.key == "a" * 64


def test_blob_ref_carries_only_what_addresses_the_bytes() -> None:
    """I5. Anything else makes two refs to the same blob compare and hash unequal.

    `size_bytes` was the one piece of speculative generality in the package, and it
    defeated the thing the ref exists for: the frozen hash covers every field, so a
    ref rebuilt from a `Page` row with an unknown size would miss the crop cache that
    D-011 content addressing is supposed to give for free.
    """
    assert set(BlobRef.model_fields) == {"key", "content_type"}


@pytest.mark.parametrize(
    "bad_content_type",
    ["image/PNG", "IMAGE/png", "text/plain; charset=utf-8", "image", "", "image/png "],
)
def test_blob_ref_content_type_must_be_canonical(bad_content_type: str) -> None:
    """The store canonicalises; uppercase or parameters would fork the hash.

    Two refs to one blob that differ only in `image/PNG` versus `image/png` are two
    cache entries, which is exactly the failure `size_bytes` was dropped to avoid.
    Declared as a `pattern` rather than a validator because a validator would be
    executable code, which this package forbids (AC4).
    """
    with pytest.raises(ValidationError):
        BlobRef(key="a" * 64, content_type=bad_content_type)


@pytest.mark.parametrize("good", ["image/png", "application/pdf", "image/svg+xml"])
def test_blob_ref_accepts_canonical_content_types(good: str) -> None:
    assert BlobRef(key="a" * 64, content_type=good).content_type == good


def test_blob_ref_is_frozen_and_hashable() -> None:
    """D-014.5 and D-011: a frozen ref can key a crop cache across stage re-runs."""
    ref = BlobRef(key="b" * 64, content_type="image/png")
    with pytest.raises(ValidationError):
        ref.key = "c" * 64
    assert hash(ref) == hash(BlobRef(key="b" * 64, content_type="image/png"))


# ---------------------------------------------------------------------------
# Stage seams whose shape is load-bearing for a later task
# ---------------------------------------------------------------------------


def test_ingest_takes_a_guide_id_rather_than_the_whole_aggregate() -> None:
    """A narrower seam: an ingestor has no business reading `status` or `last_error`.

    Those belong to the state machine (P0-06), and an adapter holding the aggregate
    is an adapter that can drive it.
    """
    signature = inspect.signature(Ingestor.ingest, eval_str=True)
    parameters = [p for name, p in signature.parameters.items() if name != "self"]
    assert [(p.name, p.annotation) for p in parameters] == [
        ("guide_id", uuid.UUID),
        ("source", BlobRef),
    ]


def test_part_extractor_sees_the_regions_the_layout_stage_already_found() -> None:
    """I6. Without them the seam re-finds the part table the previous stage located.

    `LayoutAnalyzer` has already produced the `PART_TABLE` region, and PLAN.md 2.2
    names a table-structure model as the Phase 2 depth -- which consumes a table
    crop, not a page. Mirrors `StepSegmenter.segment`, which takes its upstream
    regions for the same reason.
    """
    signature = inspect.signature(PartExtractor.extract, eval_str=True)
    parameters = [p for name, p in signature.parameters.items() if name != "self"]
    assert [p.name for p in parameters] == ["page", "regions", "image"]
    assert signature.parameters["regions"].annotation == Sequence[Region]


# ---------------------------------------------------------------------------
# AC3 -- JobQueue
# ---------------------------------------------------------------------------


def test_jobqueue_declares_exactly_the_four_queue_verbs() -> None:
    assert sorted(public_methods(JobQueue)) == ["claim", "complete", "enqueue", "fail"]


def test_claim_may_return_nothing() -> None:
    """An empty queue is the normal case for a 1s-poll worker, not an exception."""
    signature = inspect.signature(JobQueue.claim, eval_str=True)
    assert signature.return_annotation == JobRecord | None


def test_enqueue_is_keyed_by_guide_and_stage() -> None:
    """D-007: idempotency is per `(guide_id, stage)`, so those are the queue's key."""
    signature = inspect.signature(JobQueue.enqueue, eval_str=True)
    assert [name for name in signature.parameters if name != "self"] == ["guide_id", "stage"]


def test_job_record_is_a_frozen_snapshot_with_client_generated_id() -> None:
    """D-014.1/D-014.5. The worker holds a claim snapshot; the queue owns the truth."""
    record = JobRecord(guide_id=uuid.uuid4(), stage=GuideStatus.RASTERIZED)
    assert isinstance(record.id, uuid.UUID)
    assert record.state is JobState.PENDING
    assert record.attempts == 0
    assert record.claimed_by is None
    with pytest.raises(ValidationError):
        record.attempts = 1


def test_job_record_forbids_extra_fields() -> None:
    """D-014. A stray column name from the store must not ride along unvalidated."""
    with pytest.raises(ValidationError):
        JobRecord(guide_id=uuid.uuid4(), stage=GuideStatus.RASTERIZED, lock_id=7)  # type: ignore[call-arg]


def test_job_record_carries_its_own_backoff_deadline() -> None:
    """P0-05 AC3 schedules retries with exponential backoff.

    Without `next_attempt_at` on the record, backoff is invisible through the port:
    a test could only observe it by reading the `jobs` table directly, which is the
    Postgres detail D-006 keeps out of this seam. Defaults to now, so a fresh job is
    due immediately and "due" is one comparison rather than a None branch.
    """
    record = JobRecord(guide_id=uuid.uuid4(), stage=GuideStatus.RASTERIZED)
    assert record.next_attempt_at.tzinfo is not None
    assert record.next_attempt_at <= datetime.now(UTC)


def test_job_record_timestamps_are_timezone_aware() -> None:
    record = JobRecord(guide_id=uuid.uuid4(), stage=GuideStatus.RASTERIZED)
    assert record.created_at.tzinfo is not None


def test_job_states_cover_the_queue_lifecycle() -> None:
    """P0-05 AC3 needs a terminal `dead` state once `max_attempts` is exhausted."""
    assert {state.value for state in JobState} == {
        "pending",
        "claimed",
        "done",
        "failed",
        "dead",
    }


# ---------------------------------------------------------------------------
# AC4 -- `ports/` defines no runtime implementation
#
# Four independent signals, because any one of them alone is defeatable:
#   1. every function body in the module is exactly `...`
#   2. nothing in `ports/` structurally satisfies a port
#   3. every class is a Protocol, a Pydantic value object, or an enum
#   4. there are no module-level functions at all
#
# The boundary, stated so nobody reads more into a green run than is there: all four
# are checks on *definitions* -- a `def`, a `class`, or a name bound by one. A bare
# module-level statement with a side effect is outside every one of them:
#
#     _REGISTRY: dict[str, str] = {}
#     _REGISTRY["png"] = "image/png"   # passes 1-4
#
# Deliberate. That shape is not a drift anyone arrives at by accident -- a registry
# grows as a function or a class first, and those are covered -- so the package
# docstring claims only what these four prove, rather than a fifth signal being added
# to chase it.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("module_id", "path"), MODULE_CASES, ids=MODULE_IDS)
def test_no_port_module_defines_a_function_with_a_body(module_id: str, path: Path) -> None:
    """AC4, signal 1: no executable function body anywhere in the package.

    Scoped to the whole module rather than to Protocol class bodies. The narrower
    version had a hole wide enough to drive the package's own house style through:
    a `@property` or `@model_validator` on `BlobRef` or `JobRecord` is executable
    code inside a class the census deliberately allows, and `domain/bbox.py` and
    `domain/step.py` both carry exactly that pattern. Signal 1 only walked Protocol
    classdefs, signal 2 needs full port conformance, signal 3 permits the
    `BaseModel` base, and signal 4 walks `module.body` so a method is invisible to
    it by construction -- all four passed it.
    """
    offenders = [
        f"{module_id}:{fn.lineno} def {fn.name}"
        for fn in ast.walk(parse(path))
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and not is_declaration_only(fn)
    ]
    assert not offenders, (
        "Every function in ports/ must have a body of exactly `...` (D-008: no ABCs, "
        f"no template methods, no helpers). Found executable bodies at: {offenders}"
    )


@pytest.mark.parametrize(("module_id", "path"), MODULE_CASES, ids=MODULE_IDS)
def test_no_port_module_defines_a_class_that_implements_a_port(module_id: str, path: Path) -> None:
    """AC4, signal 2. The structural check: would this class pass as an adapter?

    `issubclass` against a runtime-checkable, method-only Protocol is exactly the
    question "does this class have the port's methods", which is the definition of
    an implementation under structural typing.
    """
    # Precondition, stated rather than assumed: `issubclass` against a Protocol that
    # is not @runtime_checkable raises TypeError, so without this the test would fail
    # with someone else's error and look like it had done its job (B-004's rule).
    not_checkable = [
        p.__name__ for p in ALL_PROTOCOLS if not getattr(p, "_is_runtime_protocol", False)
    ]
    assert not not_checkable, (
        f"Cannot run the structural check: {not_checkable} are not @runtime_checkable."
    )

    dotted = module_name_for(path)
    namespace = vars(importlib.import_module(dotted))
    offenders = [
        f"{module_id}: {name} implements {proto.__name__}"
        for name, obj in namespace.items()
        if isinstance(obj, type)
        and obj.__module__ == dotted
        and not getattr(obj, "_is_protocol", False)
        for proto in ALL_PROTOCOLS
        if issubclass(obj, proto)
    ]
    assert not offenders, f"ports/ must declare seams, never cross them (D-008): {offenders}"


@pytest.mark.parametrize(("module_id", "path"), MODULE_CASES, ids=MODULE_IDS)
def test_no_port_module_defines_anything_but_protocols_enums_and_value_objects(
    module_id: str, path: Path
) -> None:
    """AC4, signal 3. Catches a partial implementation that signal 2 would miss."""
    allowed_bases = {"Protocol", "BaseModel", "StrEnum"}
    offenders = [
        f"{module_id}:{node.lineno} class {node.name}"
        for node in parse(path).body
        if isinstance(node, ast.ClassDef)
        and not any(base_name(base) in allowed_bases for base in node.bases)
    ]
    assert not offenders, (
        "Every class in ports/ must be a Protocol, a Pydantic value object or an "
        f"enum. Found: {offenders}"
    )


@pytest.mark.parametrize(("module_id", "path"), MODULE_CASES, ids=MODULE_IDS)
def test_no_port_module_defines_a_module_level_function(module_id: str, path: Path) -> None:
    """AC4, signal 4. Kept after signal 1 was generalised, for the degenerate case.

    Signal 1 subsumes this one for any function with a real body. It does not cover
    `def helper(): ...` at module level, which is declaration-only and still has no
    business here: a helper in ports/ is the first inch of an adapter.
    """
    offenders = [
        f"{module_id}:{node.lineno} def {node.name}"
        for node in parse(path).body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    assert not offenders, f"ports/ declares seams; behaviour belongs in adapters/: {offenders}"


@pytest.mark.parametrize(("module_id", "path"), MODULE_CASES, ids=MODULE_IDS)
def test_no_port_module_imports_infrastructure(module_id: str, path: Path) -> None:
    """AC3, generalised. D-006 backs the queue with Postgres; the port must not know.

    `ports/` may import `stepkit_core.domain` -- dependencies point inward -- but
    importing a driver here would make the seam unusable without a database, which
    is the entire reason the seam exists.
    """
    offenders: list[str] = []
    for node in ast.walk(parse(path)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        offenders += [
            f"{module_id}: {name}"
            for name in names
            if name.split(".")[0] in FRAMEWORKS_FORBIDDEN_IN_PORTS
        ]
    assert not offenders, f"Infrastructure imported into a declaration-only layer: {offenders}"


# ---------------------------------------------------------------------------
# Package surface
# ---------------------------------------------------------------------------


def test_every_protocol_is_exported_from_the_package_root() -> None:
    """A port nobody can import from `stepkit_core.ports` is a port nobody will use."""
    exported = set(ports_package.__all__)
    assert {proto.__name__ for proto in ALL_PROTOCOLS} <= exported


def test_the_contract_covers_every_protocol_the_package_defines() -> None:
    """Guards this file against rotting: a new Protocol must be added to the census.

    Discovery walks the package's files; the census is hand-written because it is
    what records the stage/infrastructure split that AC1, AC2 and AC3 are each
    scoped to. Discovery is the authority and the census is the claim, so adding
    `ports/notifier.py` fails here until it is classified -- and, until then, it is
    also unchecked by every AC1 test, all of which parametrize over the census.
    """
    discovered = set(discovered_protocols())
    claimed = {proto.__name__ for proto in ALL_PROTOCOLS}
    assert discovered == claimed, (
        f"Defined under ports/ but unclassified (and therefore untested by every AC1 "
        f"test): {sorted(discovered - claimed)}. In the census but no longer defined: "
        f"{sorted(claimed - discovered)}."
    )


def test_every_discovered_protocol_is_re_exported_from_the_package_root() -> None:
    """A Protocol reachable only by its module path is one callers will not find."""
    missing = sorted(set(discovered_protocols()) - set(ports_package.__all__))
    assert not missing, f"Defined under ports/ but absent from __all__: {missing}"


def test_value_objects_are_the_only_models_ports_adds() -> None:
    """Keeps `ports/` from quietly becoming a second domain layer."""
    models = {
        name
        for name, obj in vars(ports_package).items()
        if isinstance(obj, type) and issubclass(obj, BaseModel)
    }
    assert models == {"BlobRef", "JobRecord"}
