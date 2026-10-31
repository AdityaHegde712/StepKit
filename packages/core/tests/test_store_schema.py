"""Schema-level guarantees, read off the SQLAlchemy metadata without a database.

These are deliberately separate from `test_store_repositories.py`. Every assertion here
is about a *declaration*, and B-004 is the standing warning for that class of test: a
constraint and its declaration are the same line of code, so a suite that has only ever
been green proves nothing about them. The implementation was therefore written once with
the columns and none of the constraints, and every assertion below was read failing by
its own message before the constraint was added.

No container is needed, so these run even where a Postgres service is unavailable. That
is the opposite of a silent skip: `test_store_repositories.py` still *fails* without one
(AC5 forbids SQLite), and this file narrows how much of the schema that failure is the
only evidence for.
"""

from __future__ import annotations

import pytest
from sqlalchemy import CheckConstraint, DateTime, Enum, String, Table, Uuid

from stepkit_core.domain import BLOB_KEY_PATTERN, GuideStatus, RegionKind
from stepkit_core.domain.guide import PUBLIC_SLUG_PATTERN
from stepkit_core.ports import JobState
from stepkit_core.store.models import STAGE_OUTPUT_TABLES, Base

# P0-04 AC1, verbatim.
EXPECTED_TABLES = frozenset(
    {"guides", "guide_versions", "pages", "regions", "steps", "parts", "jobs"}
)

# Every foreign key in the schema, and the parent it must cascade from. AC1 words the
# chain "guide -> version -> step -> region", which does not match the domain: `Region`
# carries `page_id`, not `step_id`, and `Step` carries `guide_id`. The domain is
# authoritative (P0-02 is locked), so the cascade path is guide -> page -> region.
EXPECTED_FOREIGN_KEYS = {
    ("guide_versions", "guide_id"): "guides",
    ("pages", "guide_id"): "guides",
    ("regions", "page_id"): "pages",
    ("steps", "guide_id"): "guides",
    ("parts", "guide_id"): "guides",
    ("jobs", "guide_id"): "guides",
}

# Columns that persist a value the domain already constrains. The width is half the
# contract and the CHECK is the other half: `String(64)` alone still accepts 64
# characters of `../../` once a key reaches the DB by a path that skipped Pydantic, and
# `LocalBlobStore` joins these keys to a filesystem path in P0-07 (D-015.4).
GUARDED_TEXT_COLUMNS = [
    ("guides", "source_blob_key", 64, BLOB_KEY_PATTERN),
    ("guides", "public_slug", 32, PUBLIC_SLUG_PATTERN),
    ("pages", "image_blob_key", 64, BLOB_KEY_PATTERN),
]

TIMESTAMP_COLUMNS = [
    ("guides", "created_at"),
    ("guides", "updated_at"),
    ("guide_versions", "published_at"),
    ("jobs", "created_at"),
    ("jobs", "next_attempt_at"),
    ("jobs", "claimed_at"),
]


def _table(name: str) -> Table:
    return Base.metadata.tables[name]


def _check_constraint_texts(table: Table) -> list[str]:
    return [
        str(constraint.sqltext)
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    ]


def test_schema_declares_exactly_the_seven_required_tables() -> None:
    """AC1. Exactly, not at least: a stray table is schema nobody migrates deliberately."""
    assert set(Base.metadata.tables) == EXPECTED_TABLES


@pytest.mark.parametrize(
    ("child", "column", "parent"),
    [(child, column, parent) for (child, column), parent in EXPECTED_FOREIGN_KEYS.items()],
)
def test_foreign_key_cascades_on_delete(child: str, column: str, parent: str) -> None:
    """AC1. Without `ondelete`, deleting a guide raises instead of collecting its rows.

    SQLAlchemy's ORM-side `cascade="all, delete"` would not help: repositories issue bulk
    `DELETE` statements against tables, which never load the children the ORM would walk.
    """
    matching = [
        fk
        for fk in _table(child).foreign_keys
        if fk.parent.name == column and fk.column.table.name == parent
    ]
    assert matching, f"{child}.{column} has no foreign key to {parent}"
    assert matching[0].ondelete == "CASCADE", (
        f"{child}.{column} -> {parent} must be ON DELETE CASCADE, got {matching[0].ondelete!r}"
    )


def test_every_foreign_key_in_the_schema_is_accounted_for() -> None:
    """A new, uncascaded FK must fail this file rather than be discovered by a delete."""
    actual = {
        (table.name, fk.parent.name): fk.column.table.name
        for table in Base.metadata.tables.values()
        for fk in table.foreign_keys
    }
    assert actual == EXPECTED_FOREIGN_KEYS


def test_public_slug_has_a_unique_index() -> None:
    """AC6. The slug is what a printed QR code resolves through; two guides cannot share it."""
    unique_column_sets = [
        {column.name for column in index.columns}
        for index in _table("guides").indexes
        if index.unique
    ]
    assert {"public_slug"} in unique_column_sets, (
        f"guides.public_slug needs a unique index; unique indexes found: {unique_column_sets}"
    )


@pytest.mark.parametrize(("table_name", "column_name", "length", "pattern"), GUARDED_TEXT_COLUMNS)
def test_durable_constrained_string_is_bounded_and_checked(
    table_name: str, column_name: str, length: int, pattern: str
) -> None:
    """D-015.4. The column may not be wider than the domain, and must re-state the charset."""
    column = _table(table_name).columns[column_name]
    assert isinstance(column.type, String)
    assert column.type.length == length, (
        f"{table_name}.{column_name} is {column.type.length} wide; the domain allows {length}"
    )
    texts = _check_constraint_texts(_table(table_name))
    assert any(pattern in text for text in texts), (
        f"{table_name}.{column_name} has no CHECK enforcing {pattern!r}; checks present: {texts}"
    )


@pytest.mark.parametrize(("table_name", "column_name"), TIMESTAMP_COLUMNS)
def test_timestamp_column_is_timezone_aware(table_name: str, column_name: str) -> None:
    """D-014.2. A naive `TIMESTAMP` silently drops the offset an `AwareDatetime` carries."""
    column = _table(table_name).columns[column_name]
    assert isinstance(column.type, DateTime)
    assert column.type.timezone is True, (
        f"{table_name}.{column_name} must be TIMESTAMPTZ, not a naive TIMESTAMP"
    )


@pytest.mark.parametrize(
    ("table_name", "column_name"),
    [(table_name, "id") for table_name in sorted(EXPECTED_TABLES)] + TIMESTAMP_COLUMNS,
)
def test_no_column_has_a_server_side_default(table_name: str, column_name: str) -> None:
    """D-014.1/D-014.2. Ids and timestamps arrive from the application, never from the DB.

    A `DEFAULT now()` makes a retried insert write a different timestamp than the one the
    domain object already carries, which turns an idempotent D-007 re-run into a row that
    differs from the one it replaced.
    """
    column = _table(table_name).columns[column_name]
    assert column.server_default is None, (
        f"{table_name}.{column_name} has server_default={column.server_default!r}; "
        "ids and timestamps are generated in the domain (D-014)"
    )


@pytest.mark.parametrize("table_name", sorted(EXPECTED_TABLES))
def test_primary_key_is_a_client_generated_uuid(table_name: str) -> None:
    """D-014.1. Client-generated UUIDs are what make a retried insert a detectable duplicate."""
    column = _table(table_name).columns["id"]
    assert isinstance(column.type, Uuid)
    assert column.primary_key


@pytest.mark.parametrize(
    ("table_name", "column_name", "enum_cls"),
    [
        ("guides", "status", GuideStatus),
        ("regions", "kind", RegionKind),
        ("jobs", "stage", GuideStatus),
        ("jobs", "state", JobState),
    ],
)
def test_enum_column_stores_member_values_not_member_names(
    table_name: str,
    column_name: str,
    enum_cls: type[GuideStatus] | type[RegionKind] | type[JobState],
) -> None:
    """`RegionKind.DIAGRAM` is the token `diagram` on the wire (domain/enums.py).

    SQLAlchemy's `Enum` persists member *names* unless told otherwise, so the default
    would store `DIAGRAM` -- a second vocabulary for the same value, which is exactly the
    mapping-table drift D-015.3 refuses.
    """
    column = _table(table_name).columns[column_name]
    assert isinstance(column.type, Enum)
    assert list(column.type.enums) == [member.value for member in enum_cls]


def test_stage_output_tables_cover_every_row_producing_stage() -> None:
    """AC4/D-007. The deletion scope is data, so a new stage cannot forget to declare one."""
    declared = {
        stage: tuple(table.name for table in tables)
        for stage, tables in STAGE_OUTPUT_TABLES.items()
    }
    assert declared == {
        GuideStatus.RASTERIZED: ("pages",),
        GuideStatus.LAID_OUT: ("regions",),
        GuideStatus.SEGMENTED: ("steps",),
        GuideStatus.ENRICHED: ("parts",),
    }


def test_pending_jobs_are_unique_per_guide_and_stage() -> None:
    """P0-05 AC4's schema half. A partial index is what makes a duplicate enqueue a no-op.

    Unconditional uniqueness would be wrong: a guide is legitimately rasterized, failed,
    and rasterized again, so only the *pending* row may be unique.
    """
    partial = [
        index
        for index in _table("jobs").indexes
        if index.unique
        and {column.name for column in index.columns} == {"guide_id", "stage"}
        and index.dialect_options["postgresql"].get("where") is not None
    ]
    assert partial, "jobs needs a unique index on (guide_id, stage) restricted to pending rows"


def test_every_identity_column_is_a_uuid() -> None:
    """A `str` foreign key would round-trip through Pydantic and compare unequal."""
    offenders = [
        f"{table.name}.{column.name}"
        for table in Base.metadata.tables.values()
        for column in table.columns
        if column.name.endswith("_id") and not isinstance(column.type, Uuid)
    ]
    assert not offenders, offenders


def test_metadata_has_a_naming_convention() -> None:
    """Alembic can only emit `DROP CONSTRAINT` for a constraint that has a name.

    Without a convention the CHECK constraints above are anonymous in the migration, and
    AC2's downgrade is the direction that discovers it.
    """
    assert set(Base.metadata.naming_convention) >= {"ix", "uq", "ck", "fk", "pk"}
