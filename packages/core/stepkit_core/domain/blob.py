"""The shape of a blob key, shared by every field that stores one.

The domain holds no `BlobRef` -- that is a storage concern and lives in `ports/`
(D-015.2) -- but it does hold two *keys*, `Guide.source_blob_key` and
`Page.image_blob_key`, and they are the copies that persist. The constraint belongs
wherever the value is durable, not only on the ephemeral handle that produced it.

This is a `str` constant with no dependency, so sharing it costs the domain nothing
and `ports/blobstore.py` imports it from here. Dependencies point inward.
"""

from __future__ import annotations

# A lowercase SHA-256 hex digest. The preimage is pinned so two adapters cannot
# dedup differently: it is `sha256(data)` over exactly the bytes handed to
# `BlobStore.put`, with no salt, no length prefix and no framing of any kind, and
# the digest is rendered with `hexdigest()`. A Phase 4 migration that re-uploads
# every blob to R2 must reproduce the same keys or content addressing silently
# stops deduplicating across the boundary.
#
# This is also a security boundary, not only a correctness one: `LocalBlobStore`
# joins these keys to a filesystem path in P0-07, so the charset is what stops a
# stored key reading as `../../etc/passwd`.
BLOB_KEY_PATTERN = r"^[0-9a-f]{64}$"
