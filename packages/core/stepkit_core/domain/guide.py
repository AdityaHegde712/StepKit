"""The aggregate root and its published snapshots."""

from __future__ import annotations

import uuid

from pydantic import AwareDatetime, ConfigDict, Field, field_validator

from ._base import DomainModel
from ._time import utc_now
from .blob import BLOB_KEY_PATTERN
from .enums import GuideStatus

# Lowercase alphanumerics only. Not an entropy policy -- P0-14 owns how many bits the
# slug carries -- but a charset contract, because this string is interpolated into the
# public route `/g/{slug}` and burned into a printed QR code. `../..`, whitespace and
# case variants are all excluded here so no consumer has to remember to exclude them.
PUBLIC_SLUG_PATTERN = r"^[a-z0-9]{8,32}$"

# A display label, never a path. Checked by `_filename_must_be_a_plain_label` rather
# than a `pattern=`: the class would need an escaped backslash and a `\x00-\x1f` range,
# and a mis-escaped character class is a silently wider filter. Membership tests cannot
# be mis-escaped.
FILENAME_SEPARATORS = ("/", "\\")
LOWEST_PRINTABLE_CODEPOINT = 0x20


class Guide(DomainModel):
    """Mutable working state for one uploaded manual.

    A Guide is what the pipeline state machine advances and what a reviewer edits.
    It is never what a QR code resolves to -- that is `GuideVersion`.
    """

    # Ids are generated here, not by the database. A stage that times out after
    # COMMIT but before its ack is retried; with a client-generated id the retry
    # writes the same primary key and the insert is a detectable duplicate rather
    # than a second row (D-007 idempotency per `(guide_id, stage)`).
    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    source_filename: str = Field(min_length=1, max_length=255)
    # Content-addressed (D-011/D-015.4). Constrained here and not only on the
    # ephemeral `ports.BlobRef`, because this is the copy that persists and the
    # one `LocalBlobStore` joins to a filesystem path in P0-07.
    source_blob_key: str = Field(pattern=BLOB_KEY_PATTERN)
    public_slug: str = Field(pattern=PUBLIC_SLUG_PATTERN)
    status: GuideStatus = GuideStatus.RECEIVED
    # Set when a stage raises; cleared on the next successful transition. Bounded
    # because it round-trips into an API response -- P0-06 must write a sanitised
    # summary, not `repr(exc)`, and a truncation error here is the signal that it did not.
    last_error: str | None = Field(default=None, max_length=2000)
    created_at: AwareDatetime = Field(default_factory=utc_now)
    # Store-managed, deliberately: assigning `guide.status` does NOT refresh this.
    # A `model_validator(mode="after")` that stamped it would also fire during
    # `model_validate_json`, so a round-tripped Guide would come back with a different
    # `updated_at` than it was dumped with -- breaking AC5 and, worse, rewriting the
    # field every time a row is read. The repository (P0-04) owns the stamp.
    updated_at: AwareDatetime = Field(default_factory=utc_now)

    @field_validator("source_filename")
    @classmethod
    def _filename_must_be_a_plain_label(cls, value: str) -> str:
        """The upload's filename is shown to a reviewer; it is never joined to a path.

        Rejects path separators (so a crafted multipart filename cannot read as a
        traversal anywhere downstream), C0 control characters (which forge log lines),
        and whitespace-only values, which satisfy `min_length=1` and name nothing.
        """
        if not value.strip():
            raise ValueError("source_filename must contain a non-whitespace character")
        if any(sep in value for sep in FILENAME_SEPARATORS):
            raise ValueError("source_filename is a label, not a path; it may not contain / or \\")
        if any(ord(char) < LOWEST_PRINTABLE_CODEPOINT for char in value):
            raise ValueError("source_filename may not contain control characters")
        return value


class GuideVersion(DomainModel):
    """An immutable published snapshot of a Guide.

    `/g/{slug}` resolves to the highest `version_number`, and `/g/{slug}/v/{n}` to a
    specific one, so an already-printed QR code keeps working across re-publishes
    (PLAN.md 2.4 step 8).

    `frozen=True` today protects only the version *pointer* -- these four fields. It
    does not yet make the published content immutable: the rendered payload is still
    assembled from live `Step` rows, which D-007 lets any stage replace. Until P0-09
    captures a frozen `GuideDocument` on this model (P0-09 AC5/AC6), re-running
    SEGMENTED can change what an existing version resolves to.
    """

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    guide_id: uuid.UUID
    version_number: int = Field(gt=0)
    published_at: AwareDatetime = Field(default_factory=utc_now)
