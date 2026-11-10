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

**`Cache-Control: immutable`, because the key is the content.** `LocalBlobStore.put`
digests exactly the bytes it is handed, so the content under a key can never change and a
year-long cache with an `ETag` equal to the key is not an optimism, it is arithmetic. The
bytes are read *before* the conditional check: a 304 decided first would answer a key that
names nothing, which is a wrong answer dressed as a cheap one.
"""

from __future__ import annotations

from typing import Final

from fastapi import APIRouter, HTTPException, Request, Response, status

from stepkit_api.deps import resources
from stepkit_api.routers.player import _is_fresh
from stepkit_core.ports import BlobRef

__all__ = [
    "ALLOWED_IMAGE_TYPES",
    "CACHE_CONTROL",
    "NOT_FOUND_DETAIL",
    "OCTET_STREAM",
    "router",
]

router = APIRouter(tags=["blobs"])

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


@router.get(
    "/blobs/{key}",
    response_class=Response,
    summary="The bytes a document's image URL addresses",
    responses={
        200: {"content": {"image/png": {}}, "description": "The stored bytes."},
        304: {"description": "The client already holds these bytes."},
        404: {"description": "Nothing is stored under this key."},
    },
)
async def read_blob(request: Request, key: str) -> Response:
    """Serve one blob, with the headers that make it safe to put on this origin.

    No `pattern` on `key` on purpose: the store's own guard is the one that must hold,
    and a route-level copy would make a traversal attempt fail somewhere this handler
    cannot see -- which is how a guard stops having a probe (B-009).
    """
    blobs = resources(request).blobs
    # `model_construct`, not `BlobRef(...)`: pydantic's pattern would be a second spelling
    # of the charset rule and would intercept exactly the input `_path` exists to refuse.
    ref = BlobRef.model_construct(key=key, content_type=_PROBE_CONTENT_TYPE)
    try:
        data = await blobs.get(ref)
    except (OSError, ValueError) as exc:
        # `ValueError` is the store's charset refusal; `OSError` covers the absent file
        # and a key that happens to name a directory. One answer for all of them.
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND_DETAIL) from exc

    validator = f'"{key}"'
    content_type = sniff_content_type(data)
    headers = {
        "ETag": validator,
        "Cache-Control": CACHE_CONTROL,
        # Mandatory on this route. See the module docstring.
        "X-Content-Type-Options": "nosniff",
    }
    if content_type not in ALLOWED_IMAGE_TYPES:
        headers["Content-Disposition"] = "attachment"
    if _is_fresh(request.headers.get("if-none-match"), validator):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(content=data, media_type=content_type, headers=headers)
