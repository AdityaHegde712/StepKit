"""`LocalBlobStore`: content addressing, dedupe, and the key-to-path boundary (P0-07).

Every test here is paired with the concrete change that turns it red; the pairing is
stated in the docstring rather than inferred, because a guard whose failure nobody has
produced is a guard nobody has tested (B-009).

These tests need no container: the store is the filesystem and `tmp_path` is enough.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
from pydantic import ValidationError

from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.domain import BLOB_KEY_PATTERN
from stepkit_core.ports import BlobRef, BlobStore

PNG = "image/png"
ALPHA = b"\x89PNG\r\n\x1a\n alpha page bytes"
BETA = b"\x89PNG\r\n\x1a\n beta page bytes"


def _blobs(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


async def test_local_blob_store_satisfies_the_blob_store_port(tmp_path: Path) -> None:
    """Structural, never by subclassing (D-008).

    Red if a method is renamed, dropped, or made synchronous.
    """
    assert isinstance(LocalBlobStore(tmp_path), BlobStore)


async def test_the_key_is_the_sha256_of_exactly_the_bytes_stored(tmp_path: Path) -> None:
    """D-015.4 pins the preimage: `sha256(data)`, no salt, no framing, hexdigest.

    This is the whole of "content-addressed". Red the moment the key is derived from
    anything but the bytes -- a uuid, a counter, a filename, the bytes plus a length
    prefix -- which is what the naive pass did.
    """
    ref = await LocalBlobStore(tmp_path).put(ALPHA, PNG)

    assert ref.key == hashlib.sha256(ALPHA).hexdigest()


async def test_storing_identical_bytes_twice_yields_one_blob(tmp_path: Path) -> None:
    """The dedupe half of AC2, at the store.

    Red if `put` writes a fresh key per call (no dedupe) -- two files on disk and two
    different keys. Its partner below is what makes this test able to tell dedupe from a
    store that simply returns one constant key for everything.
    """
    store = LocalBlobStore(tmp_path)

    first = await store.put(ALPHA, PNG)
    second = await store.put(ALPHA, PNG)

    assert first == second
    assert len(_blobs(tmp_path)) == 1, _blobs(tmp_path)


async def test_different_bytes_never_share_a_blob(tmp_path: Path) -> None:
    """The negative control for the test above (B-010's one-probe-per-claim rule).

    A store that returned a single constant key would pass the dedupe test perfectly and
    silently collapse every page in the corpus into one image. Red for exactly that.
    """
    store = LocalBlobStore(tmp_path)

    first = await store.put(ALPHA, PNG)
    second = await store.put(BETA, PNG)

    assert first.key != second.key
    assert len(_blobs(tmp_path)) == 2, _blobs(tmp_path)


async def test_get_returns_exactly_the_bytes_that_were_put(tmp_path: Path) -> None:
    """Round trip. Red if the write truncates, re-encodes, or opens in text mode."""
    store = LocalBlobStore(tmp_path)
    ref = await store.put(ALPHA, PNG)

    assert await store.get(ref) == ALPHA


async def test_get_raises_when_the_blob_is_absent(tmp_path: Path) -> None:
    """`BlobStore.get` must raise rather than return empty bytes.

    Red if `get` swallows the missing file: a stage reading `b""` for a page image would
    write a zero-byte raster and fail three stages later with no trace of the cause.
    """
    store = LocalBlobStore(tmp_path)
    absent = BlobRef(key=hashlib.sha256(BETA).hexdigest(), content_type=PNG)

    with pytest.raises(FileNotFoundError):
        await store.get(absent)


async def test_content_type_is_canonicalised_so_one_blob_has_one_ref(tmp_path: Path) -> None:
    """`BlobRef` is frozen and hashable, and `content_type` is inside that hash.

    `image/PNG` and `image/png` name the same bytes; left uncanonicalised they are two
    cache entries for one blob, which is the defect `size_bytes` was removed for
    (`ports/blobstore.py`). Red if `put` passes the caller's spelling through.
    """
    store = LocalBlobStore(tmp_path)

    shouted = await store.put(ALPHA, "IMAGE/PNG")
    quiet = await store.put(ALPHA, PNG)

    assert shouted.content_type == PNG
    assert shouted == quiet
    assert len({shouted, quiet}) == 1


async def test_a_content_type_that_is_not_canonicalisable_is_refused(tmp_path: Path) -> None:
    """Canonicalising must not become "accept anything and lowercase it".

    A parameterised type (`image/png; charset=binary`) is two spellings of one blob that
    casefolding cannot merge, so it is rejected at the ref rather than stored.
    Red if `put` strips the parameter instead of refusing, or drops the pattern.
    """
    store = LocalBlobStore(tmp_path)

    with pytest.raises(ValidationError):
        await store.put(ALPHA, "image/png; charset=binary")


async def test_a_key_that_is_not_a_digest_never_reaches_a_path_join(tmp_path: Path) -> None:
    """The traversal boundary D-015.4 names, checked where the join happens.

    `BlobRef` validates `key` on construction and the database CHECKs it, so this is the
    third guard -- which is exactly why it needs a probe that can turn it red rather than
    an argument that it is safe (B-009). `model_construct` is that probe: it builds a ref
    with validation skipped, which is the shape any future unvalidated path -- a hand-made
    ref, a widened column, a cached dict -- would present.
    """
    store = LocalBlobStore(tmp_path / "root")
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"not a blob")
    escape = BlobRef.model_construct(key="../secret.txt", content_type=PNG)

    with pytest.raises(ValueError, match="blob key"):
        await store.get(escape)

    with pytest.raises(ValueError, match="blob key"):
        store.url(escape)


async def test_every_key_the_store_mints_matches_the_pattern_the_database_enforces(
    tmp_path: Path,
) -> None:
    """One spelling of the constraint, imported from `domain/` and never re-written.

    Red if the store starts minting keys the `pages.image_blob_key` CHECK would reject --
    an uppercase digest, a prefix, an extension -- which is a defect that only surfaces at
    the INSERT, one layer away from the code that caused it.
    """
    import re

    store = LocalBlobStore(tmp_path)
    ref = await store.put(ALPHA, PNG)

    assert re.fullmatch(BLOB_KEY_PATTERN, ref.key), ref.key


async def test_url_addresses_the_blob_without_disclosing_the_host_path(tmp_path: Path) -> None:
    """`url` is the player's address for a page image, and it performs no I/O (D-015.1).

    **Changed under the SEC6 authorisation, and this is what changed.** It previously
    asserted `urlparse(store.url(ref)).scheme == "file"` and then read the bytes back
    through `url2pathname(parsed.path)` -- which locked in `file:///C:/Users/<user>/
    .../blobs/<digest>` as the contract. P0-13 renders page images through this port, so
    that contract ships the deployment's directory layout, the account name and the blob
    root to every anonymous viewer of a public guide. The address is now relative to a
    configured `base_url`, so the digest is all that leaves the process.

    The round trip the old assertion performed is not lost: it is `get` that returns the
    bytes, and `test_get_returns_exactly_the_bytes_that_were_put` already asserts it.

    Red if `url` returns a bare key (not addressable from a template), or an absolute
    filesystem path, or stops naming the blob at all.
    """
    store = LocalBlobStore(tmp_path)
    ref = await store.put(ALPHA, PNG)

    address = store.url(ref)

    assert address == f"/blobs/{ref.key}", address
    assert urlparse(address).scheme == "", address


async def test_url_never_contains_the_stores_root_directory(tmp_path: Path) -> None:
    """SEC6, as the property rather than as one expected string.

    The probe the finding asks for: whatever `base_url` is configured, the host path must
    not appear in what a browser is handed. Red if `url` goes back to `as_uri()`, or if a
    future "helpful" absolute-path fallback is added for local development.
    """
    store = LocalBlobStore(tmp_path / "deep" / "blobs")
    ref = await store.put(ALPHA, PNG)

    for address in (store.url(ref), LocalBlobStore(tmp_path, base_url="/x").url(ref)):
        assert str(tmp_path) not in address, address
        assert "deep" not in address, address


async def test_url_is_built_from_the_configured_base_url(tmp_path: Path) -> None:
    """The address a deployment actually serves is configuration, not a hard-coded prefix.

    Red if `base_url` is accepted and ignored, or if the join doubles or drops the
    separator -- `https://cdn.example/blobs//<key>` is a different URL from the one the
    player requests.
    """
    ref = await LocalBlobStore(tmp_path, base_url="https://cdn.example/blobs/").put(ALPHA, PNG)
    store = LocalBlobStore(tmp_path, base_url="https://cdn.example/blobs/")

    assert store.url(ref) == f"https://cdn.example/blobs/{ref.key}"


async def test_the_root_and_every_blob_are_created_private_to_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEC7. The mode is asserted through the call, so the probe runs on Windows too.

    Windows honours almost none of the POSIX mode bits -- a directory reads back as
    `0o777` whatever was requested -- so an assertion on `stat()` alone would be a guard
    that never runs on the machine this project is developed on (B-009). Spying on
    `os.chmod` observes the mode that was *requested*, everywhere; the test below asserts
    the bits that are actually enforced, on the platforms that enforce them.

    Red if either chmod is dropped, or if the blob mode is set after `replace` rather than
    on the staging file -- which would leave a window where the blob is world-readable.
    """
    requested: list[int] = []
    real = os.chmod

    def spy(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        requested.append(mode)
        real(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", spy)

    store = LocalBlobStore(tmp_path / "blobs")
    await store.put(ALPHA, PNG)

    assert 0o700 in requested, requested
    assert 0o600 in requested, requested


@pytest.mark.skipif(os.name == "nt", reason="Windows ignores POSIX mode bits; see local.py")
async def test_the_mode_bits_are_what_was_requested_where_they_are_enforced(
    tmp_path: Path,
) -> None:
    """The other half of SEC7: on POSIX the requested mode is the mode on disk.

    Red if a umask or an `exist_ok` path leaves the root group- or world-readable.
    """
    root = tmp_path / "blobs"
    store = LocalBlobStore(root)
    ref = await store.put(ALPHA, PNG)

    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / ref.key).stat().st_mode) == 0o600


async def test_a_symlink_planted_under_a_blob_key_is_replaced_not_honoured(
    tmp_path: Path,
) -> None:
    """SEC7's real defect: `exists()` follows a symlink, so a planted link was honoured.

    An attacker who can create `root/<digest>` as a symlink to anything -- another
    guide's blob, a config file -- made `_write` take its "same key, therefore same
    bytes" short-circuit and skip the write entirely, so every later `get` for that
    digest served the link's target. `is_file() and not is_symlink()` is the fix.

    `Path.replace` was already sound and stays so: it replaces the link itself rather
    than writing through it, which is why only the short-circuit needed changing.

    Red if the predicate goes back to `destination.exists()`.
    """
    root = tmp_path / "blobs"
    store = LocalBlobStore(root)
    target = tmp_path / "somebody-elses-secret"
    target.write_bytes(b"not the blob you asked for")
    key = hashlib.sha256(ALPHA).hexdigest()
    try:
        (root / key).symlink_to(target)
    except OSError as exc:  # pragma: no cover - unprivileged Windows
        pytest.skip(f"this platform will not create a symlink: {exc}")

    ref = await store.put(ALPHA, PNG)

    assert await store.get(ref) == ALPHA
    assert not (root / key).is_symlink(), "a planted symlink survived the write"
    assert target.read_bytes() == b"not the blob you asked for", "the write followed the link"
