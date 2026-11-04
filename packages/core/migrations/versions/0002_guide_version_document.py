"""0002 -- `guide_versions` carries the published document (P0-09 AC5).

Until now a version was a *pointer*: `(id, guide_id, version_number, published_at)`. The
payload a QR code resolved to was assembled from live `Step` rows at read time, and
D-007 lets any stage be re-run, so re-running SEGMENTED silently changed what an
already-printed code resolved to. That is the one failure versioning exists to prevent,
which is why the column is `NOT NULL`: a nullable one would keep the pointer-only shape
representable, and a row written without a payload is a version that means nothing.

**Why a plain NOT NULL add is safe here, rather than the add-backfill-alter dance.**
`guide_versions` has no writer: P0-04 deliberately shipped the table without a repository
("P0-09 AC5 changes `GuideVersion` to carry a frozen `GuideDocument`, so writing its
repository now would be writing it twice"), and `GuideVersionRepository` arrives in the
same commit as this revision. There is no deployed database and there are no rows to
backfill. If one ever existed, this statement fails loudly on the spot rather than
inventing a document for a published guide -- which is the right failure.

The CHECK is spelled exactly as `store/models.py` spells it. They are compared character
for character by `test_every_check_constraint_in_the_live_database_matches_the_models`
(M1 finding C3), through the server's own deparser.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "guide_versions",
        sa.Column("document", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    )
    op.create_check_constraint(
        # Already final, like every name in `0001_initial`: `op.f` stops alembic
        # applying the naming convention a second time to a name that already carries it.
        op.f("ck_guide_versions_document_is_an_object"),
        "guide_versions",
        "jsonb_typeof(document) = 'object'",
    )


def downgrade() -> None:
    """Reversible, and exercised: `poe migrate-down` drops both in the right order.

    The constraint goes first. Postgres drops a column's constraints with the column, so
    the order is not strictly required -- but naming the drop is what proves the
    constraint had a deterministic name in the first place (D-016.6), and an explicit
    pair is what a reader can check against `upgrade` line for line.
    """
    op.drop_constraint(
        op.f("ck_guide_versions_document_is_an_object"),
        "guide_versions",
        type_="check",
    )
    op.drop_column("guide_versions", "document")
