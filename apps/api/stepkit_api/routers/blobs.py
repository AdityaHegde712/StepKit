"""`GET /blobs/{key}`: the bytes every `image_urls` entry in a document points at.

**This route is why `X-Content-Type-Options: nosniff` stopped being free.** The M3 sweep's
L4 finding said security headers cost nothing *today* because no uploaded-derived bytes
were served on this origin. This is the commit where that stops being true: a page raster
is derived from a stranger's PDF, it is served from the same origin as `/docs`, and a
browser that sniffs a crafted blob into `text/html` executes it there. So the header is
mandatory here, the `Content-Type` is explicit, and anything that is not an allow-listed
image is additionally marked `Content-Disposition: attachment` -- which takes a sniffed
document out of the rendering path even if the header is ever dropped.

**The content type is sniffed from the bytes against an allow-list, and not trusted from
a caller or inferred from a field.** `BlobRef.content_type` is not persisted anywhere:
`guides.source_blob_key` and `pages.image_blob_key` are bare digests (`store/models.py`),
and the only in-code answer is `PAGE_CONTENT_TYPE`. Using that constant would label the
uploaded **PDF** -- which is in the same store under its own digest -- as `image/png`,
which is exactly the mislabelling this route exists to prevent. So the bytes are read and
matched against three magic numbers; anything that matches none of them is served as
`application/octet-stream` as an attachment. The allow-list is the decision, not the
sniffing: an unknown blob is never given a renderable type.

**The charset guard is `LocalBlobStore._path`'s and there is not a second one.** The path
parameter carries no `pattern` and the ref is built with `model_construct`, so the key
reaches the store exactly as an unvalidated key would -- and `_path` re-checks the sha-256
charset with `re.fullmatch` before every join (D-015.4). A traversal attempt therefore
raises `ValueError` inside the store and is answered by the same 404 a never-stored digest
gets, rather than by a 422 that would confirm the shape of a valid key.

**The namespace is scoped to what a document reaches, and that is a property of
the database rather than of the key space.** This route served *any* key in the
store. The key is a sha-256, so it is not enumerable -- but it is a confirmation
oracle, and the M4 sweep used it to pull the original uploaded **PDF** back whole
out of `guides.source_blob_key`: 42,875 bytes beginning `%PDF-1.7`, served with
correct headers to an anonymous caller who merely held a copy of the document and
could digest it. D-032.1 reasons only about how such a blob is *labelled*; the
gap was scope, not headers. The handler now asks `pages.image_blob_key` whether
anything references the digest and answers the standard 404 when nothing does, so
`guides.source_blob_key` is unservable **by construction** rather than because
nobody knows the digest.

**The scope check is first, and its refusal is the one 404 this route has.** It
runs before the stat, so a key that is in the store but is not a page image costs
one indexed lookup and is answered exactly as a never-stored digest, a malformed
digest and a traversal attempt are -- same status, same body, same headers. A
distinguishable refusal would be the oracle this change exists to close, rebuilt
one layer up.

**`Cache-Control: immutable`, because the key is the content.** `LocalBlobStore.put`
digests exactly the bytes it is handed, so the content under a key can never change and a
year-long cache with an `ETag` equal to the key is not an optimism, it is arithmetic.

**The file is streamed, never materialised** (M4 sweep, `docs/BUGLOG.md` B-019). This
handler read the whole blob into memory and returned it as a `Response` body, so ~90
bytes of anonymous request bought 130,724 bytes of resident memory and of response -- a
~1450x amplifier, and roughly 75x cheaper in attacker bandwidth than the upload lever
B-017 closed. It is a `FileResponse` now, which hands the socket the file. The old reason
for reading everything first -- "a 304 decided first would answer a key that names
nothing" -- is kept and is satisfied by a stat and a **16-byte** read: existence is still
established before any header is set, and those first bytes are the ones the sniffer
needs anyway. The route is additionally one of three mounted behind `public_read_slot`
(`deps.py`), which is the bound on how many of these may be in flight at once.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_api.deps import public_read_slot, resources, session
from stepkit_api.routers.player import _is_fresh
from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.ports import BlobRef, BlobStore
from stepkit_core.store.repositories import StageOutputRepository

__all__ = [
    "ALLOWED_IMAGE_TYPES",
    "CACHE_CONTROL",
    "NOT_FOUND_DETAIL",
    "OCTET_STREAM",
    "router",
]

#: The public read bound (`deps.py`), mounted on the router and not written into the
#: handler: a second route added to this module inherits it by being here.
router = APIRouter(tags=["blobs"], dependencies=[Depends(public_read_slot)])

#: One sentence for a missing digest, a malformed digest and a traversal attempt alike.
NOT_FOUND_DETAIL: Final = "No content is stored at this address."

#: A year, and immutable: the address *is* the sha-256 of the body.
CACHE_CONTROL: Final = "public, max-age=31536000, immutable"

#: The only types a browser is allowed to render from this origin. Everything else is
#: handed over as a download. Spelled as what is permitted, never as what is refused.
ALLOWED_IMAGE_TYPES: Final = frozenset({"image/png", "image/jpeg", "image/webp"})

OCTET_STREAM: Final = "application/octet-stream"

#: Only what `BlobStore.put` is ever given in this project, plus the two formats a Phase 1
#: crop normaliser would plausibly emit. Matched on the file signature, which is the only
#: evidence available -- see the module docstring for why no stored field can be used.
_PNG_MAGIC: Final = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC: Final = b"\xff\xd8\xff"

#: The ref's `content_type` plays no part in addressing the bytes -- `LocalBlobStore.get`
#: uses `ref.key` and nothing else -- so this is a placeholder and not a claim.
_PROBE_CONTENT_TYPE: Final = OCTET_STREAM

#: Enough for every signature `sniff_content_type` knows: 8 bytes for PNG, 3 for JPEG, 12
#: for the RIFF container's `WEBP` form type. This number is the whole of B-019's fix --
#: the handler still needs the first bytes, and it no longer needs the rest.
_SNIFF_BYTES: Final = 16


def sniff_content_type(data: bytes) -> str:
    """The allow-listed image type these bytes are, or `application/octet-stream`.

    Deliberately strict. A near-miss is not repaired and a container is not parsed: the
    question this answers is "may a browser be told to render this", and the safe answer
    to anything uncertain is no.
    """
    if data.startswith(_PNG_MAGIC):
        return "image/png"
    if data.startswith(_JPEG_MAGIC):
        return "image/jpeg"
    # RIFF container, `WEBP` form type at byte 8. The four size bytes between them are
    # the payload length and carry no type information.
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return OCTET_STREAM


class _BlobFileResponse(FileResponse):
    """`FileResponse` with starlette's own validator and clock left off the wire.

    `set_stat_headers` otherwise adds `last-modified` from the file's mtime and an `etag`
    derived from mtime and size. The `etag` would be shadowed by ours anyway -- starlette
    uses `setdefault` -- but `last-modified` would be a second, weaker validator on an
    address whose `ETag` is a content hash, and it would state to every anonymous fetcher
    when the blob was written. `content-length` is kept, because a client that knows the
    length can tell a truncated transfer from a complete one.
    """

    def set_stat_headers(self, stat_result: os.stat_result) -> None:
        self.headers.setdefault("content-length", str(stat_result.st_size))


def _read_head(path: Path) -> bytes:
    """The first `_SNIFF_BYTES` of a regular file, or `OSError` if there is not one.

    Synchronous and separate so `asyncio.to_thread` has something to run: the handler
    sits on the one event loop serving every other request, and both `Path.is_file` and
    the open are blocking calls on a filesystem that may be a network mount.
    """
    if not path.is_file():
        raise FileNotFoundError(path)
    with path.open("rb") as handle:
        return handle.read(_SNIFF_BYTES)


def _blob_headers(key: str, content_type: str) -> dict[str, str]:
    """The headers every answer from this route carries, the 304 included."""
    headers = {
        "ETag": f'"{key}"',
        "Cache-Control": CACHE_CONTROL,
        # Mandatory on this route. See the module docstring.
        "X-Content-Type-Options": "nosniff",
    }
    if content_type not in ALLOWED_IMAGE_TYPES:
        headers["Content-Disposition"] = "attachment"
    return headers


@router.get(
    "/blobs/{key}",
    response_class=Response,
    summary="The bytes a document's image URL addresses",
    responses={
        200: {"content": {"image/png": {}}, "description": "The stored bytes."},
        304: {"description": "The client already holds these bytes."},
        404: {"description": "Nothing is stored under this key."},
        503: {"description": "Every public read slot is taken."},
    },
)
async def read_blob(
    request: Request, key: str, db: Annotated[AsyncSession, Depends(session)]
) -> Response:
    """Serve one blob, with the headers that make it safe to put on this origin.

    No `pattern` on `key` on purpose: the store's own guard is the one that must hold,
    and a route-level copy would make a traversal attempt fail somewhere this handler
    cannot see -- which is how a guard stops having a probe (B-009).

    The scope check is the first thing that happens and the last word on what this
    route will serve. A malformed key reaches it too and matches nothing, so the
    store's charset guard is still the one that refuses a traversal attempt when a
    key gets past this -- D-032.2 is untouched, and `test_the_store_refuses_a_non
    _digest_key_before_it_becomes_a_path` still observes it directly.
    """
    async with db.begin():
        # The session is released at the end of this block, not at the end of the
        # response: a `FileResponse` streaming 128 KiB must not hold a connection
        # from a pool of fifteen while it does (D-033.1, and `deps.py`).
        referenced = await StageOutputRepository(db).page_image_is_referenced(key)
    if not referenced:
        # The same 404 as a never-stored digest, by construction: one sentence,
        # one status, one set of headers, raised before any of them are computed.
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND_DETAIL)

    blobs = resources(request).blobs
    # `model_construct`, not `BlobRef(...)`: pydantic's pattern would be a second spelling
    # of the charset rule and would intercept exactly the input `_path` exists to refuse.
    ref = BlobRef.model_construct(key=key, content_type=_PROBE_CONTENT_TYPE)
    if not isinstance(blobs, LocalBlobStore):
        # The port promises bytes and not a path (D-015), so a store that is not a local
        # directory is served the way this route always served it. There is exactly one
        # implementation today (D-008), and this branch is what keeps D-011's R2 swap a
        # change in `main.py` rather than a rewrite here.
        return await _read_through_the_port(request, blobs, ref, key)
    try:
        path = blobs.path_for(ref)
        head = await asyncio.to_thread(_read_head, path)
    except (OSError, ValueError) as exc:
        # `ValueError` is the store's charset refusal; `OSError` covers the absent file
        # and a key that happens to name a directory. One answer for all of them.
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND_DETAIL) from exc

    content_type = sniff_content_type(head)
    headers = _blob_headers(key, content_type)
    if _is_fresh(request.headers.get("if-none-match"), headers["ETag"]):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return _BlobFileResponse(path, media_type=content_type, headers=headers)


async def _read_through_the_port(
    request: Request, blobs: BlobStore, ref: BlobRef, key: str
) -> Response:
    """The pre-B-019 path, for any `BlobStore` that is not a local directory."""
    try:
        data = await blobs.get(ref)
    except (OSError, ValueError) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND_DETAIL) from exc
    content_type = sniff_content_type(data)
    headers = _blob_headers(key, content_type)
    if _is_fresh(request.headers.get("if-none-match"), headers["ETag"]):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(content=data, media_type=content_type, headers=headers)
