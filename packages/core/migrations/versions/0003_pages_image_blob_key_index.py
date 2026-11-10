"""0003 -- index `pages.image_blob_key`, because a public read now asks about it.

`GET /blobs/{key}` served any key in the store, not only keys a published document
reaches. The key is a sha-256 so it is not enumerable, but it is a confirmation oracle:
anyone holding a copy of a document can compute its digest and learn whether it was
uploaded here, and then retrieve it -- which is how the M4 sweep pulled the original
uploaded **PDF** back whole out of `guides.source_blob_key`.

The fix narrows the route to keys some page names as its image, which turns the lookup
into a query on this column on the hottest public route in the service: one scan is a
page plus eight images, and eight of those nine requests run it. Without an index that
is a sequential scan of `pages` per image, growing with every guide ever ingested, run
by an anonymous caller -- i.e. the scoping fix would have bought a disclosure bound and
sold an availability one.

**Not unique.** Content addressing (D-011) means two guides rasterized from the same
manual at the same DPI produce the same digest for the same page, which is the
deduplication the digest exists for. A unique index would make the second ingest fail.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-10
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Spelled once and used by both directions, so `upgrade` and `downgrade` cannot name
#: two different indexes -- which is the shape that leaves an orphan behind a green
#: downgrade. `op.f` marks the name as already final (D-016.6), exactly as 0002 does.
INDEX_NAME = "ix_pages_image_blob_key"


def upgrade() -> None:
    op.create_index(op.f(INDEX_NAME), "pages", ["image_blob_key"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f(INDEX_NAME), table_name="pages")
