"""`GET /guides/{id}/qr.png`: the printed address a phone resolves (P0-14).

**This is the last link in the walking skeleton's thread.** `docs/LESSONS.md` L-005
re-ordered Phase 0 around the definition of a walking skeleton -- the thinnest end-to-end
thread that *runs*, demonstrable from day one with every layer deliberately bad -- and
this route is where the thread reaches a phone. The page it resolves to is raw JSON and
looks terrible; that is correct and intended, and P0-13 replaces that layer while the
thread keeps running.

**The code points at the route that serves content today, not at the one the plan names.**
PLAN.md 2.4 and the AC say `{PUBLIC_BASE_URL}/g/{slug}`. `PUBLIC_BASE_URL` is the Next.js
app, which P0-13 creates and which does not exist; nothing serves `/g/{slug}`. Encoding it
now would print a dead link, which is the one outcome that makes the re-ordering
pointless. So the origin comes from `ApiSettings.player_base_url` -- `PLAYER_BASE_URL`,
falling back to `API_BASE_URL` -- and the path is `PLAYER_PATH_TEMPLATE`. Both constants
live in `stepkit_api.settings` and both are named there as the two literals P0-13 flips.

**AC4's binding half is unchanged and is enforced here: the origin is never hardcoded.**
A phone cannot resolve `localhost`, so a response built from a literal is scannable,
well-formed and useless -- a failure no assertion about status codes or content types can
see. The probe that holds it configures a non-localhost origin and reads the payload back
out of the PNG.

**Nothing here is a new disclosure, but it is worth being exact about what it is.** This
route trades a guide id for the guide's slug -- that is its purpose, and `GET /guides/{id}`
deliberately withholds the slug (D-026). It is sound only while the id is at least as hard
to guess as the slug it reveals: `Guide.id` is a `uuid4` at 122 random bits against the
slug's 82.7 (D-025.5). A sequential or time-ordered id would make the whole corpus walkable
from one upload with no change to this file, which is why that property has a probe rather
than a paragraph.

**A code is issued for a guide at any status.** The slug is minted at upload and never
changes, so the symbol is correct for the guide's whole life and a label can be printed
before the pipeline finishes -- which is the order the physical workflow actually happens
in. Gating issuance on `SERVABLE_STATUSES` would make a printable label a function of
pipeline state and would add a second status oracle beside `GET /guides/{id}`, which
already answers that question to whoever holds the id.
"""

from __future__ import annotations

import hashlib
import io
import uuid
from typing import Annotated, Any, Final

import qrcode
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_api.deps import public_read_slot, resources, session
from stepkit_api.routers.guides import NO_SUCH_GUIDE_DETAIL

# Imported rather than restated: the RFC 9110 `If-None-Match` comparison is already
# written once, for `/player/{slug}`, and a second hand-rolled copy of weak-validator
# matching is a drift hazard for the sake of five lines. Lifting it into a shared module
# is the right end state and is a change to `routers/player.py`, which this task does not
# own -- recorded in TASKS.md rather than taken quietly.
from stepkit_api.routers.player import _is_fresh
from stepkit_api.settings import (
    MIN_MODULE_MM,
    PLAYER_PATH_TEMPLATE,
    PRINTED_WIDTH_MM,
    QR_ERROR_CORRECTION,
    QUIET_ZONE_MODULES,
    player_url,
)
from stepkit_core.store.repositories import GuideRepository

__all__ = [
    "BOX_SIZE_PX",
    "CACHE_CONTROL",
    "MIN_MODULE_MM",
    "PLAYER_PATH_TEMPLATE",
    "PRINTED_WIDTH_MM",
    "QR_ERROR_CORRECTION",
    "QUIET_ZONE_MODULES",
    "render_png",
    "router",
]

#: The public read bound (`deps.py`). `render_png` is CPU work on the event loop and
#: the response is a PNG an anonymous caller does not have to ask for twice, so this
#: route belongs behind the same slot as the page and the blobs.
router = APIRouter(tags=["qr"], dependencies=[Depends(public_read_slot)])

#: Pixels per module in the rendered PNG. Eight keeps a version-4 symbol at 328 px --
#: large enough to scan straight off a laptop screen, which is how this gets demonstrated
#: before anything is printed, and small enough that the response is a few kilobytes.
#: It has no bearing on AC3: printed scannability is decided by module *pitch* in
#: millimetres, which is `PRINTED_WIDTH_MM` over the module count, not by raster size.
BOX_SIZE_PX: Final = 8

#: A guide's slug is minted once and never changes, and the origin is deployment
#: configuration, so this response is the same bytes for the life of the guide. A printed
#: label is scanned many times; `must-revalidate` keeps a re-pointed deployment one
#: conditional request away rather than a whole `max-age` away.
CACHE_CONTROL: Final = "public, max-age=3600, must-revalidate"

#: OpenAPI needs telling, because the return annotation is `Response` and FastAPI would
#: otherwise document this route as returning JSON.
PNG_RESPONSE: Final[dict[int | str, dict[str, Any]]] = {
    200: {"content": {"image/png": {}}, "description": "The QR code."}
}


def render_png(payload: str) -> bytes:
    """A PNG of `payload` at error-correction level M, with its full quiet zone.

    `fit=True` picks the smallest version that holds the data. Nothing bounds the version
    here on purpose: the bound belongs to `ApiSettings`, which can see the longest URL
    this deployment will ever produce and refuses at load rather than at scan time.
    """
    code = qrcode.QRCode(
        error_correction=QR_ERROR_CORRECTION, box_size=BOX_SIZE_PX, border=QUIET_ZONE_MODULES
    )
    code.add_data(payload)
    code.make(fit=True)
    buffer = io.BytesIO()
    code.make_image().save(buffer, format="PNG")
    return buffer.getvalue()


def _etag(payload: str) -> str:
    """A strong validator over the one thing that decides these bytes.

    Derived from the payload and not from the guide id, so a deployment re-pointed at a
    new origin invalidates every label's cache entry without anybody remembering to.
    Hashed, for the reason `/player/{slug}` hashes its own: an ETag is echoed by every
    cache on the path, and a bare slug in a header is the value this service exists to
    keep off the wire until somebody scans the code.
    """
    return f'"{hashlib.sha256(payload.encode()).hexdigest()[:32]}"'


@router.get(
    "/guides/{guide_id}/qr.png",
    responses=PNG_RESPONSE,
    response_class=Response,
    summary="A QR code resolving to this guide's player address",
)
async def read_guide_qr(
    request: Request, guide_id: uuid.UUID, db: Annotated[AsyncSession, Depends(session)]
) -> Response:
    """AC1. Typed `uuid.UUID`, so a malformed id is refused before it becomes a query."""
    origin = resources(request).settings.player_base_url
    async with db.begin():
        guide = await GuideRepository(db).get(guide_id)
    if guide is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_GUIDE_DETAIL)
    payload = player_url(origin, guide.public_slug)
    validator = _etag(payload)
    headers = {"ETag": validator, "Cache-Control": CACHE_CONTROL}
    if _is_fresh(request.headers.get("if-none-match"), validator):
        # Before the render, never after: a 304 decided afterwards costs exactly what it
        # exists to save, which is the mistake `/player/{slug}` names in its own docstring.
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(content=render_png(payload), media_type="image/png", headers=headers)
