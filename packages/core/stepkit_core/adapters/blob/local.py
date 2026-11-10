"""`LocalBlobStore`: content-addressed bytes on the filesystem (D-011, P0-07).

**The key is the content and nothing else.** `put` returns `sha256(data).hexdigest()`
over exactly the bytes it was handed -- no salt, no length prefix, no framing -- which is
the preimage D-015.4 pins in `domain/blob.py`. Two consequences the rest of the pipeline
depends on: a D-007 stage re-run rewrites the same keys and therefore the same files, and
two pages with identical pixels are one blob, which is AC2's dedupe.

**The caller never chooses a key, and a key is never trusted as a path.** `BlobStore.put`
takes no key parameter by design, so the only keys in circulation are digests this module
minted or digests the database read back through a CHECK. `_path` still re-checks the
charset before every join, because this is the one place in the project where a stored
string becomes a filesystem path (D-015.4 calls it a path-traversal boundary). That third
guard is not kept on reasoning alone -- B-009's rule -- it has a probe:
`test_a_key_that_is_not_a_digest_never_reaches_a_path_join` builds a ref with
`model_construct`, which is the shape any future unvalidated key would present.

**Writes are atomic and idempotent.** Bytes land in a staging file and are moved into
place with `Path.replace`, so a crash mid-write cannot leave a truncated blob under a key
that promises a digest. An existing blob is left untouched: its content is already known
to be identical, and rewriting it would only widen the window in which a reader sees a
partial file.

**The root and the blobs are owner-only, and a planted symlink is not honoured.** The
root is created `0o700` and every blob is `0o600`, set on the staging file so there is no
window in which a finished blob is world-readable. The idempotence short-circuit tests
`is_file() and not is_symlink()` rather than `exists()`, which follows a link: a symlink
planted at `root/<digest>` previously made the write a no-op and every later `get` for
that digest served the link's target. On Windows these mode bits are largely advisory --
the file system is governed by ACLs -- so they harden a POSIX deployment and state the
intent elsewhere rather than pretending to enforce it.

**The URL is not the path.** `url` returns `<base_url>/<digest>`, relative by default.
P0-13 serves page images through this port to anonymous viewers, and the previous
`file:` URI disclosed the deployment's directory layout to all of them.

**Blocking I/O runs in a thread.** The worker is one asyncio loop driving every guide, so
a synchronous 11 MB write would stall every other in-flight stage for its duration.
`url` is the exception the port already states: it derives an address and performs no I/O.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from pathlib import Path
from typing import Final

from stepkit_core.domain import BLOB_KEY_PATTERN
from stepkit_core.ports import BlobRef

__all__ = ["DEFAULT_BASE_URL", "LocalBlobStore"]

#: Compiled from the domain's constant, never re-spelled (D-015.4, D-016's drift rule).
_KEY: Final = re.compile(BLOB_KEY_PATTERN)

#: Relative, so nothing about the host leaves the process (SEC6). A deployment serving
#: blobs from a CDN passes an absolute one; the player only ever sees what is configured.
DEFAULT_BASE_URL: Final = "/blobs"

#: Owner only. See `LocalBlobStore.__init__` for what these mean on Windows.
_ROOT_MODE: Final = 0o700
_BLOB_MODE: Final = 0o600


class LocalBlobStore:
    """A `BlobStore` over one directory. Satisfies the port structurally (D-008)."""

    def __init__(self, root: Path, *, base_url: str = DEFAULT_BASE_URL) -> None:
        # Resolved once so the containment argument in `_path` is independent of the
        # process working directory (P0-02a owns anchoring). It no longer has anything to
        # do with `url`, which has not addressed the filesystem since SEC6.
        self._root = Path(root).resolve()
        # `base_url` is the address space the blobs are *served* from, which is a
        # deployment fact and has no relation to where they are stored. One trailing
        # slash is stripped so the join below cannot produce `.../blobs//<key>`.
        self._base_url = base_url.rstrip("/")
        self._root.mkdir(parents=True, exist_ok=True, mode=_ROOT_MODE)
        # Also set explicitly: `mkdir`'s mode is masked by the process umask when it
        # creates the directory and ignored entirely when `exist_ok` finds one already
        # there, so a root left behind by an earlier, looser version would keep its
        # permissions. On Windows these bits are largely advisory -- the file system is
        # governed by ACLs and a directory reads back as 0o777 whatever was asked for --
        # so this hardens a POSIX deployment and documents the intent everywhere else.
        self._root.chmod(_ROOT_MODE)

    async def put(self, data: bytes, content_type: str) -> BlobRef:
        """Store `data` under its own digest and return the ref.

        `content_type` is canonicalised to lowercase here because `BlobRef` is frozen and
        hashable and the type is inside that hash: `image/PNG` and `image/png` would
        otherwise be two refs to one blob and miss the crop cache the ref exists to
        enable. A type carrying parameters is refused rather than rewritten -- rewriting
        would be this method guessing which spelling the caller meant.
        """
        ref = BlobRef(
            key=hashlib.sha256(data).hexdigest(), content_type=content_type.strip().lower()
        )
        await asyncio.to_thread(self._write, ref.key, data)
        return ref

    async def get(self, ref: BlobRef) -> bytes:
        """Return the stored bytes, raising `FileNotFoundError` if they are absent.

        Absence is an error, never `b""`: a stage handed empty bytes for a page image
        writes a zero-byte raster and fails somewhere else entirely.
        """
        return await asyncio.to_thread(self._path(ref.key).read_bytes)

    def url(self, ref: BlobRef) -> str:
        """The blob's public address. Synchronous, and performs no I/O (D-015.1).

        **Never the host path (SEC6).** This returned `self._path(key).as_uri()` until
        the P0-07 security sweep, i.e. `file:///C:/Users/<user>/.../blobs/<digest>`.
        P0-13 renders page images through this port into a server-rendered public page,
        so that string would have shipped the deployment's directory layout, the account
        it runs as and the blob root to every anonymous viewer of a guide. The key is
        still re-checked here, because the digest is the one part of the address that
        comes from stored data.
        """
        return f"{self._base_url}/{self._path(ref.key).name}"

    def path_for(self, ref: BlobRef) -> Path:
        """Where these bytes are on this host, for a caller that can stream a file.

        **Not on the `BlobStore` port, and deliberately so** (D-015, D-008). A presigned
        R2 object has no path, so a port method would be one every future implementation
        had to lie about. `/blobs/{key}` narrows to this class to use it and keeps the
        read-the-bytes path for anything else, which is the only arrangement in which an
        R2 swap is a change in `main.py` and nowhere else.

        **The guard is still `_path`'s.** This performs the same charset re-check every
        other join goes through and raises the same `ValueError`, so a key that reaches
        here unvalidated is refused by the one rule D-015.4 names and not by a second
        copy of it at the route (D-032.2). Existence is the caller's question: this
        returns where the file would be, exactly as `url` returns where it would be
        served.
        """
        return self._path(ref.key)

    def _path(self, key: str) -> Path:
        """The one place a key becomes a path, and the one place it is re-checked."""
        if not _KEY.fullmatch(key):
            raise ValueError(f"blob key is not a sha-256 hex digest: {key!r}")
        return self._root / key

    def _write(self, key: str, data: bytes) -> None:
        destination = self._path(key)
        # `is_file() and not is_symlink()`, not `exists()`: `exists()` follows a symlink,
        # so a link planted at `root/<digest>` satisfied it and the write was skipped
        # entirely -- every later `get` for that digest then served whatever the link
        # pointed at. Here the short-circuit is taken only for a real file, which is the
        # only thing that can actually be "the same bytes" (SEC7).
        #
        # The write path itself was already sound: `Path.replace` replaces the symlink
        # rather than writing through it, so the planted link is removed by the move.
        if destination.is_file() and not destination.is_symlink():
            # Same key, therefore same bytes. Nothing to do, and nothing to risk.
            return
        # The staging name carries a uuid so two workers storing the same blob at the
        # same moment cannot write through each other's partial file.
        staging = self._root / f".{key}.{uuid.uuid4().hex}.part"
        try:
            staging.write_bytes(data)
            # Set on the staging file, before it is visible under its key: doing it after
            # `replace` would leave a window in which the blob is readable by everyone.
            # Advisory on Windows -- see `__init__`.
            staging.chmod(_BLOB_MODE)
            staging.replace(destination)
        finally:
            staging.unlink(missing_ok=True)
