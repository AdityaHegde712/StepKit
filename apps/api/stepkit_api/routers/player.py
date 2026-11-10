"""The public read route: what a printed QR code resolves to (AC4).

**A stored version wins over a fresh assembly, always.** D-023.5 put the whole
`GuideDocument` in `guide_versions.document` so that a D-007 re-run of SEGMENTED -- which
is routine, and is the documented way to improve a guide -- cannot change what an
already-printed code shows. P0-09 built the column and the reader and then noted that
nothing read a version yet, so nothing in the *service* enforced the preference. This
handler is that enforcement: `GuideVersionRepository.latest` first, and the live rows
only when a guide has never been published.

Assembling for an unpublished `DRAFTED` guide is not a weakening of that rule. There is
no frozen payload to prefer, and refusing would 404 every guide in the window between
the pipeline finishing and a reviewer approving -- which is the entire window P0-13's
review UI works in.

**Every refusal is the same status, the same body and the same headers.** D-001 ships no
authentication, so the public slug is the only thing between a stranger and a guide. A
404 that distinguished "this slug names a guide that is not ready" from "this slug names
nothing" would confirm guesses, which turns an 82-bit slug into a search space with an
oracle attached. Same status, same body, same headers, for a missing guide, a guide
mid-pipeline, and a drafted guide whose rows no longer assemble.

**The claim is about those three and not about timing** (SEC5; D-025.4 amended to match).
The `DraftInvalid` 404 is returned after a version lookup, four list queries and a whole
assembly attempt; the other two are returned after one query. Equalising that would mean
doing the expensive work on every refusal, which is the opposite of what the caching
below exists for -- and the oracle it would close is not one an attacker can reach: the
timing channel separates two *valid* slugs, and holding a valid slug already costs the
82.7 bits (D-025.5) this route is protecting. Stated rather than quietly relied on,
because "every refusal is the same refusal" was the wider claim and it was not true.

**The route is conditional, because a QR code is scanned more than once** (SEC3). A
published guide re-serialises its stored JSONB on every hit; an unpublished drafted one
runs four unbounded list queries and builds and validates a whole `GuideDocument`. Both
are now preceded by a validator computed from the guide row and, where there is one, the
version pointer -- so a repeat scan carrying `If-None-Match` is answered 304 before any
of that work starts. The bound on the work itself is `MAX_DOCUMENT_STEPS`, in
`pipeline/draft.py`, where it also binds the publish path.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_api.deps import public_read_slot, resources, session
from stepkit_core.domain import (
    PUBLIC_SLUG_PATTERN,
    Guide,
    GuideDocument,
    GuideStatus,
    GuideVersion,
)
from stepkit_core.pipeline.draft import DraftInvalid, assemble_document
from stepkit_core.ports import BlobStore
from stepkit_core.store.repositories import (
    GuideRepository,
    GuideVersionRepository,
    StageOutputRepository,
)

__all__ = [
    "DRAFT_CACHE_CONTROL",
    "NOT_FOUND_DETAIL",
    "PUBLISHED_CACHE_CONTROL",
    "SERVABLE_STATUSES",
    "ResolvedGuide",
    "document_for",
    "resolve_guide",
    "router",
]

# Behind the same public-read bound as `/g/{slug}`, `/blobs/{key}` and the QR route
# (B-019, D-033). This route was left unmounted when that bound shipped, which left the
# measured hole half-open: it is an equally anonymous read and it does *more* database
# work per request than the HTML page, because it assembles the document without the
# page's cheaper validator path. "The three routes M4 added" was the wrong frame -- the
# property is "every anonymous read on this origin", and a bound mounted per-route is a
# bound that the next route has to remember to ask for.
router = APIRouter(tags=["player"], dependencies=[Depends(public_read_slot)])

#: The two statuses a guide may be read at. Spelled as the set of what *is* servable and
#: never as the complement of what is not: a new `GuideStatus` added to the enum must be
#: opted in here, rather than becoming publicly readable the moment it exists.
SERVABLE_STATUSES: Final = frozenset({GuideStatus.DRAFTED, GuideStatus.PUBLISHED})

NOT_FOUND_DETAIL: Final = "No guide is published at this address."

#: A published version is immutable for its version number, so it may sit in a shared
#: cache -- but `must-revalidate` keeps a re-publish one conditional request away rather
#: than a whole `max-age` away, which matters because the address is printed on furniture.
PUBLISHED_CACHE_CONTROL: Final = "public, max-age=300, must-revalidate"
#: An unpublished draft is working state a reviewer is actively changing, so every hit
#: revalidates. The ETag is what makes that cheap: the answer is usually 304.
DRAFT_CACHE_CONTROL: Final = "public, no-cache"


def _etag(*parts: object) -> str:
    """A strong validator over the facts that decide what this route returns.

    Hashed rather than concatenated, so the header carries no version number, no
    timestamp and no guide id: an ETag is echoed by every cache and proxy on the path,
    and a bare `"3"` on a printed address is a statement about how often that guide has
    been re-published.
    """
    digest = hashlib.sha256("\x00".join(str(part) for part in parts).encode()).hexdigest()
    return f'"{digest[:32]}"'


def _is_fresh(header: str | None, validator: str) -> bool:
    """RFC 9110 `If-None-Match`: a list, `*`, and weak comparison for this method.

    Written out rather than taken from a framework because there is none here: starlette
    implements conditional responses for `FileResponse` only. The weak prefix is stripped
    on both sides -- a cache is entitled to weaken a validator it stores, and a 304 is
    correct for a weak match on a GET.
    """
    if not header:
        return False
    wanted = validator.removeprefix("W/")
    return any(
        candidate.strip().removeprefix("W/") in ("*", wanted) for candidate in header.split(",")
    )


@dataclass(frozen=True)
class ResolvedGuide:
    """What a servable slug resolves to, before the expensive half runs.

    Split out of the handler so `routers/page.py` renders exactly what `/player/{slug}`
    serves. The two routes differ only in their representation; the 404 rules, the
    version preference and the validator are one implementation, because two copies of
    "every refusal is the same refusal" is one copy that will drift.
    """

    guide: Guide
    version: GuideVersion | None
    validator: str
    cache_control: str


async def resolve_guide(db: AsyncSession, slug: str, *salt: object) -> ResolvedGuide:
    """Find the guide this slug names, or raise the one 404 this service publishes.

    `salt` is mixed into the validator so two representations of one guide -- the JSON
    document and the HTML page -- cannot collide in a cache that was handed the same
    `ETag` for different bodies.
    """
    guide = await GuideRepository(db).get_by_slug(slug)
    if guide is None or guide.status not in SERVABLE_STATUSES:
        # Raised before any header is set, so a refusal carries none of them: an
        # ETag on a 404 would be an oracle the body deliberately is not, and a
        # cached 404 on a printed address outlives the approval that would fix it.
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND_DETAIL)
    version = await GuideVersionRepository(db).latest(guide.id)
    if version is not None:
        return ResolvedGuide(
            guide=guide,
            version=version,
            validator=_etag("v", guide.id, version.version_number, version.published_at, *salt),
            cache_control=PUBLISHED_CACHE_CONTROL,
        )
    # `updated_at` is stamped by `GuideRepository.set_status`, which the runner
    # calls in the same transaction as every `replace` (D-017), so a D-007 re-run
    # of SEGMENTED moves it. It is the one field on the guide row that does.
    return ResolvedGuide(
        guide=guide,
        version=None,
        validator=_etag("d", guide.id, guide.status.value, guide.updated_at, *salt),
        cache_control=DRAFT_CACHE_CONTROL,
    )


async def document_for(
    resolved: ResolvedGuide, db: AsyncSession, blobs: BlobStore
) -> GuideDocument:
    """The stored payload if there is one, else the document the live rows make."""
    if resolved.version is not None:
        return resolved.version.document
    try:
        return await assemble_document(resolved.guide, StageOutputRepository(db), blobs)
    except DraftInvalid as exc:
        # A drafted guide whose rows no longer assemble -- a D-019 cascade caught
        # mid-rebuild, say. The same 404 and the same body as every other refusal,
        # for the reason in the module docstring: a distinct answer here is an
        # existence oracle. `DraftInvalid` is user-facing (D-021.3) and its message
        # is still what `Guide.last_error` carries, so the diagnosis is not lost --
        # it is on the status endpoint, which is not the public route.
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND_DETAIL) from exc


@router.get(
    "/player/{slug}",
    response_model=GuideDocument,
    summary="The published document a QR code resolves to",
)
async def read_player(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(session)],
    slug: Annotated[str, Path(pattern=PUBLIC_SLUG_PATTERN)],
) -> GuideDocument | Response:
    """AC4. The stored version if there is one; otherwise the document the rows make.

    The slug is constrained by the same pattern the domain and the database CHECK use
    (D-014.3), imported rather than re-spelled -- three consumers each remembering to
    exclude `../`, whitespace and case variants is two consumers that will not. Two
    probes hold that now: one asserts the exact 422, and one patches
    `GuideRepository.get_by_slug` to raise for the duration, so "never reaches a query"
    is observed rather than inferred from a status a missing row produces too (SEC6).

    **The validator is computed before the expensive half, never after.** A 304 decided
    after the document had been assembled would cost exactly what it exists to avoid.
    """
    service = resources(request)
    async with db.begin():
        resolved = await resolve_guide(db, slug)
        if _is_fresh(request.headers.get("if-none-match"), resolved.validator):
            return Response(
                status_code=status.HTTP_304_NOT_MODIFIED,
                headers={"ETag": resolved.validator, "Cache-Control": resolved.cache_control},
            )
        response.headers["ETag"] = resolved.validator
        response.headers["Cache-Control"] = resolved.cache_control
        return await document_for(resolved, db, service.blobs)
