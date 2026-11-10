"""`GET /g/{slug}`: the page a phone shows when somebody scans the code.

**This is the last layer of the walking skeleton, and it is server-rendered HTML from
this service rather than a Next.js app (D-032).** D-009 still names `apps/web/` as the
target and nothing here contradicts it: this route renders the same `GuideDocument` that
`/player/{slug}` serves, from the same resolver, so the client that eventually replaces
it reads the JSON route and this module is deleted whole.

**`/player/{slug}` is unchanged and stays.** Its tests pin it, the QR codes issued so far
encode it, and `PLAYER_PATH_TEMPLATE` is a one-literal flip the owner makes when they
choose to point codes here.

**The path is `/g/{slug}` because PLAN.md 2.4 always said so.** The QR task landed first
(L-005) and had to encode something this service served, which is why the template points
at `/player/{slug}` today. This route is the thing that was missing.

**The 404 is a page and the wording is the JSON route's.** D-001 ships no authentication
and D-026 forbids a refusal that says which refusal it is, so a missing slug, an unready
guide and a guide whose rows no longer assemble all render the same sentence with the
same status -- the HTTPException from `resolve_guide` and `document_for` is caught here
only to change the representation, never the decision.
"""

from __future__ import annotations

from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_api.deps import public_read_slot, resources, session
from stepkit_api.player_html import (
    CONTENT_SECURITY_POLICY,
    clamp_step,
    parse_step,
    render_guide_page,
    render_not_found_page,
)
from stepkit_api.routers.player import _is_fresh, document_for, resolve_guide
from stepkit_core.domain import PUBLIC_SLUG_PATTERN

__all__ = ["HTML_SALT", "PAGE_PATH", "router"]

#: The public read bound (`deps.py`). On the router, so the page and anything later
#: mounted beside it are bounded by being here rather than by being remembered.
router = APIRouter(tags=["player"], dependencies=[Depends(public_read_slot)])

PAGE_PATH: Final = "/g/{slug}"

#: Mixed into the validator so the HTML page and the JSON document of one guide can never
#: be handed the same `ETag`. They are different bodies at different addresses, and a
#: shared validator is how a proxy serves one as the other.
HTML_SALT: Final = "html"

#: What both branches carry, identically.
#:
#: `X-Content-Type-Options` because the page embeds `<img src="/blobs/...">` from this
#: origin and `/blobs` serves bytes derived from an anonymous upload -- it is the header
#: that makes a sniffed blob a download rather than a script on this page.
#:
#: `Content-Security-Policy` is the second layer under `_text`, with the exact hashes of
#: the one stylesheet and the one script this module emits (see `player_html.py`). It is
#: on the **404 as well as the 200**, both because the refusal is a rendered page with
#: the same stylesheet in it, and because D-026's rule that the two 404s are
#: indistinguishable is a rule about headers as well as about the body: a policy on one
#: branch only would be the oracle the wording is careful not to be.
_PAGE_SECURITY_HEADERS: Final = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
}


@router.get(
    PAGE_PATH,
    response_class=HTMLResponse,
    summary="The mobile player page a QR code resolves to",
    responses={
        200: {"content": {"text/html": {}}, "description": "The guide, one step per screen."},
        404: {"content": {"text/html": {}}, "description": "No guide is served here."},
    },
)
async def read_guide_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(session)],
    slug: Annotated[str, Path(pattern=PUBLIC_SLUG_PATTERN)],
) -> Response:
    """Render one guide as a page, with `?step=` already applied server-side (AC1, AC6).

    The validator covers the selected step as well as the guide, because the page for
    `?step=5` and the page for `?step=1` are different bytes at different addresses.
    """
    service = resources(request)
    requested = parse_step(request.query_params.get("step"))
    try:
        async with db.begin():
            resolved = await resolve_guide(db, slug, HTML_SALT, requested)
            if _is_fresh(request.headers.get("if-none-match"), resolved.validator):
                return Response(
                    status_code=status.HTTP_304_NOT_MODIFIED,
                    headers={
                        "ETag": resolved.validator,
                        "Cache-Control": resolved.cache_control,
                    },
                )
            document = await document_for(resolved, db, service.blobs)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
        # The decision was made by the resolver and is not revisited; only the
        # representation changes. No `ETag` and no `Cache-Control`, exactly as the JSON
        # route's refusal carries none.
        return HTMLResponse(
            render_not_found_page(),
            status_code=status.HTTP_404_NOT_FOUND,
            headers=dict(_PAGE_SECURITY_HEADERS),
        )

    body = render_guide_page(document, clamp_step(requested, len(document.steps)))
    return HTMLResponse(
        body,
        headers={
            "ETag": resolved.validator,
            "Cache-Control": resolved.cache_control,
            **_PAGE_SECURITY_HEADERS,
        },
    )
