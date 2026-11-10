"""The SQLAlchemy mapping for the domain. Rows live here and go no further.

Nothing in this module is part of any public API. `repositories.py` converts these rows
to domain models before returning, and `test_store_boundary.py` fails the build if a row
class ever appears in a repository signature or export (P0-04 AC3).

**The schema restates constraints the domain already enforces.** That is not redundancy.
Pydantic guards the one path that goes through Python; a CHECK guards every path,
including a migration, a psql session, and a future service that writes the same tables.
Two of these columns -- `guides.source_blob_key` and `pages.image_blob_key` -- are joined
to a filesystem path by `LocalBlobStore` in P0-07, so their charset is a traversal
boundary and not only a correctness one (D-015.4).

**No server-side defaults anywhere.** Ids and timestamps are generated in the domain
(D-014.1/2). A `DEFAULT now()` would make a retried insert write a different timestamp
than the one the domain object already carries, so a D-007 re-run would produce a row
that differs from the one it replaced -- which is the opposite of idempotent.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, cast

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from stepkit_core.domain import BLOB_KEY_PATTERN, GuideStatus, RegionKind
from stepkit_core.domain.guide import PUBLIC_SLUG_PATTERN
from stepkit_core.ports import JobState

# Alembic can only emit `DROP CONSTRAINT <name>`, so every constraint needs a
# deterministic name or the downgrade half of a migration cannot be written. Without
# this the CHECKs below are anonymous and AC2's downgrade is where that is discovered.
NAMING_CONVENTION: Final = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

# Longest member of any enum stored here, with room for one longer successor.
_ENUM_LENGTH: Final = 32


def _enum(enum_cls: type[GuideStatus] | type[RegionKind] | type[JobState], name: str) -> Enum:
    """A VARCHAR + CHECK, storing member *values*.

    `values_callable` is not cosmetic: SQLAlchemy persists member *names* by default, so
    `RegionKind.DIAGRAM` would be stored as `DIAGRAM` while every JSON payload and log
    line carries `diagram` (domain/enums.py). That is a second vocabulary for one value,
    and D-015.3 refuses mapping tables precisely because they drift.

    `native_enum=False` keeps this out of PostgreSQL's `CREATE TYPE`. A native enum turns
    "add a status" into an `ALTER TYPE` that cannot run inside a transaction block on
    older servers and that alembic cannot autogenerate a downgrade for; a CHECK is
    dropped and recreated like any other constraint.
    """
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=_ENUM_LENGTH,
        values_callable=lambda cls: [member.value for member in cls],
    )


def _matches(column: str, pattern: str) -> str:
    """A POSIX-regex CHECK. Postgres-only, which AC5 already commits this project to."""
    return f"{column} ~ '{pattern}'"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class GuideRow(Base):
    __tablename__ = "guides"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    source_filename: Mapped[str] = mapped_column(String(255))
    source_blob_key: Mapped[str] = mapped_column(String(64))
    public_slug: Mapped[str] = mapped_column(String(32))
    status: Mapped[GuideStatus] = mapped_column(_enum(GuideStatus, "guide_status"))
    last_error: Mapped[str | None] = mapped_column(String(2000))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            _matches("source_blob_key", BLOB_KEY_PATTERN), name="source_blob_key_is_a_digest"
        ),
        CheckConstraint(_matches("public_slug", PUBLIC_SLUG_PATTERN), name="public_slug_charset"),
        # AC6. Two guides sharing a slug would silently reroute an already-printed QR.
        Index("ix_guides_public_slug", "public_slug", unique=True),
        # `list_by_status` is the review queue's query and the worker's recovery sweep.
        Index("ix_guides_status", "status"),
    )


class GuideVersionRow(Base):
    """A published snapshot. The payload lives in the row, not in a join (P0-09 AC5).

    `document` is the whole `GuideDocument` a QR code resolves to, stored as JSONB rather
    than rebuilt from `steps` at read time. That is the point of the column and not a
    denormalisation shortcut: under D-007 any stage may be re-run, so a version rendered
    from live `Step` rows changes whenever SEGMENTED runs again -- which is exactly the
    failure versioning exists to prevent, and it is silent. With the payload frozen here,
    an already-printed QR code resolves to the same bytes forever.

    JSONB and not TEXT, so the column can be queried and so a malformed payload is
    rejected by the server rather than by whoever parses it next.
    """

    __tablename__ = "guide_versions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    guide_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("guides.id", ondelete="CASCADE"))
    version_number: Mapped[int] = mapped_column(Integer)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    document: Mapped[dict[str, Any]] = mapped_column(JSONB)

    __table_args__ = (
        UniqueConstraint("guide_id", "version_number", name="uq_guide_versions_guide_id_version"),
        CheckConstraint("version_number > 0", name="version_number_is_positive"),
        # The domain's half of this is `GuideDocument` itself; this is the half that
        # holds for a writer that never went through Pydantic (D-016.2). A JSON scalar
        # or array satisfies `JSONB` perfectly and is not a document.
        CheckConstraint("jsonb_typeof(document) = 'object'", name="document_is_an_object"),
    )


class PageRow(Base):
    __tablename__ = "pages"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    guide_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("guides.id", ondelete="CASCADE"))
    ordinal: Mapped[int] = mapped_column(Integer)
    width_px: Mapped[int] = mapped_column(Integer)
    height_px: Mapped[int] = mapped_column(Integer)
    image_blob_key: Mapped[str] = mapped_column(String(64))

    __table_args__ = (
        UniqueConstraint("guide_id", "ordinal", name="uq_pages_guide_id_ordinal"),
        CheckConstraint(
            _matches("image_blob_key", BLOB_KEY_PATTERN), name="image_blob_key_is_a_digest"
        ),
        CheckConstraint("ordinal > 0", name="ordinal_is_positive"),
        CheckConstraint("width_px > 0 AND height_px > 0", name="dimensions_are_positive"),
        # Postgres does not index a foreign key automatically, and the guide-scoped
        # DELETE that AC1's cascade performs would otherwise scan the whole table.
        Index("ix_pages_guide_id", "guide_id"),
        # `GET /blobs/{key}` asks "is this digest referenced by any page" on every
        # image a scan loads -- a page plus eight images is nine requests, of which
        # eight run this lookup. Without the index that is eight sequential scans of
        # `pages` per scan, growing with every guide ever ingested. Not unique:
        # content addressing means two guides built from the same manual share a
        # digest, which is the deduplication D-011 exists for.
        Index("ix_pages_image_blob_key", "image_blob_key"),
    )


class RegionRow(Base):
    __tablename__ = "regions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    page_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pages.id", ondelete="CASCADE"))
    kind: Mapped[RegionKind] = mapped_column(_enum(RegionKind, "region_kind"))
    # The BBox value object is flattened to four columns rather than stored as JSONB.
    # JSONB would accept `{"x0": 2.0}` and any missing key, so the bounds below -- which
    # are the whole point of a normalized coordinate (domain/bbox.py) -- could not be
    # expressed. Four columns also make a future "regions overlapping this area" query
    # indexable, which a JSON path expression is not without extra machinery.
    x0: Mapped[float] = mapped_column(Float)
    y0: Mapped[float] = mapped_column(Float)
    x1: Mapped[float] = mapped_column(Float)
    y1: Mapped[float] = mapped_column(Float)

    __table_args__ = (
        CheckConstraint("x0 >= 0 AND y0 >= 0 AND x1 <= 1 AND y1 <= 1", name="bbox_is_on_the_page"),
        CheckConstraint("x1 > x0 AND y1 > y0", name="bbox_corners_are_ordered"),
        Index("ix_regions_page_id", "page_id"),
    )


class StepRow(Base):
    __tablename__ = "steps"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    guide_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("guides.id", ondelete="CASCADE"))
    ordinal: Mapped[int] = mapped_column(Integer)
    # NULL means no enricher has run; '' means one ran and produced nothing (D-014.4).
    instruction_text: Mapped[str | None] = mapped_column(Text)
    # An ordered array rather than a join table: render order is part of the value, and a
    # join table would need its own ordinal column plus a second DELETE in every D-007
    # re-run of SEGMENTED. The cost is no referential integrity on the ids, which is
    # acceptable because regions are replaced wholesale by their own stage and a step
    # naming a vanished region renders nothing rather than corrupting anything.
    region_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid))

    __table_args__ = (
        UniqueConstraint("guide_id", "ordinal", name="uq_steps_guide_id_ordinal"),
        CheckConstraint("ordinal > 0", name="ordinal_is_positive"),
        Index("ix_steps_guide_id", "guide_id"),
    )


class PartRow(Base):
    __tablename__ = "parts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    guide_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("guides.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    quantity: Mapped[int] = mapped_column(Integer)
    identifier: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("quantity > 0", name="quantity_is_positive"),
        CheckConstraint("length(name) > 0", name="name_is_not_empty"),
        Index("ix_parts_guide_id", "guide_id"),
    )


class JobRow(Base):
    """The queue table (D-006). P0-05 implements `JobQueue` against exactly this shape."""

    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    guide_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("guides.id", ondelete="CASCADE"))
    # The status the job drives the guide *into* (D-015.3). `RECEIVED` and `FAILED` are
    # representable here and are not legal targets; P0-06's transition table rejects them,
    # because legality depends on the guide's current status, which no CHECK can see.
    stage: Mapped[GuideStatus] = mapped_column(_enum(GuideStatus, "job_stage"))
    state: Mapped[JobState] = mapped_column(_enum(JobState, "job_state"))
    attempts: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    claimed_by: Mapped[str | None] = mapped_column(String(128))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("attempts >= 0", name="attempts_is_not_negative"),
        # P0-05 AC4's schema half: a duplicate enqueue is a no-op, not an error. The
        # index is partial on purpose -- a guide is legitimately rasterized, failed and
        # rasterized again, so only the *pending* row may be unique.
        Index(
            "uq_jobs_pending_guide_id_stage",
            "guide_id",
            "stage",
            unique=True,
            postgresql_where=text("state = 'pending'"),
        ),
        # The claim query (P0-05) orders due pending jobs by `next_attempt_at`.
        #
        # **The reclaim branch is deliberately unindexed** (M1 finding S2, settled at
        # P0-11). `claim`'s predicate is an OR: `(state IN (pending, failed) AND
        # next_attempt_at <= now)` -- which this index serves -- OR `(state = 'claimed'
        # AND claimed_at <= now - VISIBILITY_TIMEOUT)`, which it cannot filter on. The
        # second branch is left to a recheck, and that is a bounded cost rather than a
        # missing index, because **`state = 'claimed'` is a prefix of this index**: the
        # planner reaches the claimed rows by range scan and rechecks `claimed_at` over
        # only those. How many are there? One per worker process that currently holds a
        # job, because `claim` sets exactly one row to `claimed` and `complete`/`fail`
        # take it straight back out. That is a handful of rows on a table this project
        # never expects to exceed five rows per guide.
        #
        # A partial `Index("ix_jobs_claimed_at", "claimed_at", postgresql_where=text(
        # "state = 'claimed'"))` was written and rejected on two counts. It cannot serve
        # the query's `ORDER BY next_attempt_at, id` either, so the sort stays whichever
        # way this goes -- it would only narrow a set already bounded by the worker
        # count. And `claimed_at` is rewritten by *every* claim, so the index costs a
        # write on the hot path to speed up a recheck over single-digit rows. Revisit
        # when a worker count reaches the dozens, which is a Phase 4 deployment question
        # and not a Phase 0 one; it is an additive migration when it comes.
        Index("ix_jobs_state_next_attempt_at", "state", "next_attempt_at"),
    )


# D-007, as data. A stage re-run deletes exactly these tables for exactly one guide and
# writes its new rows in the same transaction. Declaring the scope here rather than
# inside each stage is what stops a new stage from quietly skipping the delete.
#
# DRAFTED, PUBLISHED, RECEIVED and FAILED are absent and must stay absent: none of them
# produces rows of its own (DRAFTED assembles rows earlier stages wrote, PUBLISHED is a
# human action), so admitting them would make `replace` a silent no-op.
#
# `MappingProxyType` for B-012's reason, which reaches further than the transition tables
# the fix was first applied to (M1 S1): this mapping decides what a `replace` deletes, so
# one importer's mutation silently redirects every later stage re-run in the process.
STAGE_OUTPUT_ROWS: Final[Mapping[GuideStatus, tuple[type[Base], ...]]] = MappingProxyType(
    {
        GuideStatus.RASTERIZED: (PageRow,),
        GuideStatus.LAID_OUT: (RegionRow,),
        GuideStatus.SEGMENTED: (StepRow,),
        GuideStatus.ENRICHED: (PartRow,),
    }
)

STAGE_OUTPUT_TABLES: Final[Mapping[GuideStatus, tuple[Table, ...]]] = MappingProxyType(
    {
        # `DeclarativeBase.__table__` is typed as the wider `FromClause`; for a mapped
        # class with a `__tablename__` it is always a `Table`.
        stage: tuple(cast("Table", row.__table__) for row in rows)
        for stage, rows in STAGE_OUTPUT_ROWS.items()
    }
)
