"""Content-addressed byte storage (D-011).

**Why `BlobRef` lives here and not in `domain/`.** `tests/test_environment.py` keeps
`stepkit_core.domain` importable with nothing but Pydantic and the standard library,
and a blob reference is not part of the assembly vocabulary -- it describes where a
byte string was put, which is a storage concern. `Page.image_blob_key` is deliberately
a plain `str` for the same reason (see `domain/page.py`). Dependencies point inward:
`ports/` may import `domain/`, and `domain/` may never import `ports/`.

**Async.** `put` and `get` move bytes across a filesystem today and across the network
once D-011's Cloudflare R2 path is taken, so both are coroutines -- the worker runs
under asyncio and a synchronous read would stall every other in-flight guide for the
duration. `url` is deliberately *not* a coroutine: it derives an address from a ref it
already holds and performs no I/O, and S3/R2 presigning is a local HMAC, not a request.
Making it `async` would spread `await` through every template render for nothing.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from stepkit_core.domain import BLOB_KEY_PATTERN

# `type/subtype`, lowercase, no parameters and no surrounding space.
CONTENT_TYPE_PATTERN = r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$"


class BlobRef(BaseModel):
    """A handle to stored bytes. The store chooses the key; the caller never does.

    Frozen, so it is hashable and can key a crop cache across stage re-runs, which is
    the dedup property D-011 buys (same convention as `domain.BBox`, D-014.5). It
    carries only what addresses the bytes: every extra field is another way for two
    refs to the same blob to compare unequal and miss that cache.

    A blob write is not transactional with the database. A stage that stores bytes
    and then rolls back leaves an orphan, which is harmless precisely because the key
    is a digest: the retry writes the same key, and a sweep can collect anything no
    row references. Deleting on rollback would be the unsafe option, since another
    guide may already reference the identical content.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str = Field(pattern=BLOB_KEY_PATTERN)
    # Canonical form only: lowercase, no parameters. The store canonicalises on the
    # way in. Not cosmetic -- the frozen hash covers this field, so `image/PNG` and
    # `image/png` would be two cache entries for one blob, which is the same defect
    # `size_bytes` was removed for. A `pattern` rather than a validator because a
    # validator would be executable code, which this package forbids (AC4).
    content_type: str = Field(pattern=CONTENT_TYPE_PATTERN)


@runtime_checkable
class BlobStore(Protocol):
    """Where page rasters and diagram crops live.

    v1 is `LocalBlobStore` over `data/blobs/` (D-011). There is exactly one
    implementation and there will be no registry (D-008).
    """

    async def put(self, data: bytes, content_type: str) -> BlobRef:
        """Store `data` and return its ref.

        The absence of a key parameter is the content-addressing contract: the store
        digests the bytes, so writing identical content twice is one blob and a D-007
        stage re-run is naturally idempotent. Storing is expected to be idempotent.

        Not transactional with the caller's database transaction -- see `BlobRef`.
        """
        ...

    async def get(self, ref: BlobRef) -> bytes:
        """Return the bytes `ref` names, raising if they are absent."""
        ...

    def url(self, ref: BlobRef) -> str:
        """An address a browser can fetch `ref` from.

        Synchronous by design -- see the module docstring. Local in v1, presigned if
        D-011's R2 path is taken; the caller may not assume the URL is permanent.
        """
        ...
