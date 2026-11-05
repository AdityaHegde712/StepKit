"""`GET /player/{slug}`: what a printed QR code resolves to (AC4).

**This is where D-023.5 stops being a property of a repository and becomes a property of
the service.** P0-09 stored the published payload and wrote the repository method that
reads it, and then noted that nothing read a version yet -- so nothing forced the public
route to prefer the stored document over a fresh assembly from live rows. A re-run of
SEGMENTED is routine (D-007), and a route that re-assembles silently changes what an
already-printed code resolves to. The probe below publishes, re-runs SEGMENTED with
*visibly* different output, and asserts both halves: the endpoint still serves the
published steps, **and** a document assembled from the live rows now differs. Either
assertion alone is worthless -- the first is green if the re-run changed nothing, and the
second is green while the endpoint quietly serves the new text.

**404 is enumerated, not sampled.** Every status that is not `DRAFTED` or `PUBLISHED` is
probed, plus a slug that names no guide at all, because the interesting failure is a
single status accidentally falling through. The two 404s are also asserted to be
indistinguishable: D-001 ships no authentication, so a slug oracle that answers "this
guide exists but is not ready" differently from "no such guide" is an enumeration
primitive over the whole corpus.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.domain import Guide, GuideStatus, Step
from stepkit_core.pipeline.draft import assemble_document, publish_guide
from stepkit_core.store.repositories import (
    GuideRepository,
    GuideVersionRepository,
    StageOutput,
    StageOutputRepository,
)

pytestmark = pytest.mark.integration

GuideFactory = Callable[..., Awaitable[Guide]]

SERVABLE = (GuideStatus.DRAFTED, GuideStatus.PUBLISHED)


async def test_a_drafted_guide_serves_the_document_assembled_from_its_rows(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """A guide that has never been published has no stored payload to prefer.

    Fails if the endpoint demands a `GuideVersion` -- every guide between DRAFTED and a
    reviewer's approval would then 404, which is the whole window P0-13's review UI works
    in.
    """
    guide = await make_drafted_guide(instruction="Fit the shelf")

    response = await client.get(f"/player/{guide.public_slug}")

    assert response.status_code == 200, response.text
    document = response.json()
    assert document["public_slug"] == guide.public_slug
    assert [step["instruction"] for step in document["steps"]] == [
        "Fit the shelf 1",
        "Fit the shelf 2",
    ]
    assert all(step["image_urls"] for step in document["steps"])


async def test_a_published_version_is_what_is_served_after_a_segmented_re_run(
    client: AsyncClient,
    db: AsyncSession,
    make_drafted_guide: GuideFactory,
    blob_root: Path,
) -> None:
    """The reason `GuideVersion` carries a payload at all (D-023.5, D-014.5).

    Fails if `/player/{slug}` assembles from live rows when a version exists. The re-run
    writes genuinely different instruction text, and the final assertion proves the live
    rows really did change -- without it, a byte-identical re-run would make the first
    assertion pass against an endpoint that re-assembles every time.
    """
    blobs = LocalBlobStore(blob_root)
    guide = await make_drafted_guide(instruction="Original")
    async with db.begin():
        version = await publish_guide(db, guide.id, blobs)
    published = version.document.model_dump(mode="json")

    before = await client.get(f"/player/{guide.public_slug}")
    assert before.json() == published, "a published guide is not served its published payload"

    # D-007 re-run of SEGMENTED, with output a reader could not mistake for the first.
    outputs = StageOutputRepository(db)
    async with db.begin():
        regions = await outputs.list_regions(guide.id)
    async with db.begin():
        await outputs.replace(
            guide.id,
            GuideStatus.SEGMENTED,
            StageOutput(
                rows=[
                    Step(
                        guide_id=guide.id,
                        ordinal=ordinal,
                        instruction_text=f"Rewritten by a later run {ordinal}",
                        region_ids=[region.id],
                    )
                    for ordinal, region in enumerate(regions, start=1)
                ]
            ),
        )

    after = await client.get(f"/player/{guide.public_slug}")

    assert after.status_code == 200, after.text
    assert after.json() == published, "the re-run changed what an already-printed QR resolves to"

    async with db.begin():
        fresh = await assemble_document(guide, outputs, blobs)
    assert fresh.model_dump(mode="json") != published, (
        "the re-run produced an identical document, so this test proves nothing"
    )
    assert [step.instruction for step in fresh.steps] == [
        "Rewritten by a later run 1",
        "Rewritten by a later run 2",
    ]


async def test_the_latest_version_is_served_after_a_re_publish(
    client: AsyncClient, db: AsyncSession, make_drafted_guide: GuideFactory, blob_root: Path
) -> None:
    """Re-publishing is what updates a printed code (PLAN.md Phase 3 exit criterion).

    Fails if the endpoint pins version 1, or reads `get(guide_id, 1)` instead of
    `latest`.
    """
    blobs = LocalBlobStore(blob_root)
    guide = await make_drafted_guide(instruction="First")
    async with db.begin():
        await publish_guide(db, guide.id, blobs)

    outputs = StageOutputRepository(db)
    async with db.begin():
        regions = await outputs.list_regions(guide.id)
    async with db.begin():
        await outputs.replace(
            guide.id,
            GuideStatus.SEGMENTED,
            StageOutput(
                rows=[
                    Step(
                        guide_id=guide.id,
                        ordinal=ordinal,
                        instruction_text=f"Second {ordinal}",
                        region_ids=[region.id],
                    )
                    for ordinal, region in enumerate(regions, start=1)
                ]
            ),
        )
    async with db.begin():
        second = await publish_guide(db, guide.id, blobs)
    assert second.version_number == 2

    response = await client.get(f"/player/{guide.public_slug}")

    assert response.json() == second.document.model_dump(mode="json")
    async with db.begin():
        latest = await GuideVersionRepository(db).latest(guide.id)
    assert latest is not None and latest.version_number == 2


@pytest.mark.parametrize("status", [status for status in GuideStatus if status not in SERVABLE])
async def test_a_guide_that_is_not_drafted_or_published_is_a_404(
    client: AsyncClient, make_guide: GuideFactory, status: GuideStatus
) -> None:
    """Enumerated over every non-servable status, so one cannot fall through unnoticed.

    Fails if the guard is written as "not RECEIVED" or any other complement of a sample
    -- a new `GuideStatus` would then be servable by default, and an unreviewed guide
    would be publicly readable.
    """
    guide = await make_guide(status=status)

    response = await client.get(f"/player/{guide.public_slug}")

    assert response.status_code == 404, f"{status.value}: {response.text}"


async def test_a_slug_that_names_no_guide_is_a_404(client: AsyncClient) -> None:
    """Fails if an unknown slug reaches the assembler and surfaces as a 500."""
    response = await client.get("/player/nosuchslug12345")

    assert response.status_code == 404, response.text


async def test_the_two_404s_are_indistinguishable(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """D-001 ships no authentication, so the 404 must not be an existence oracle.

    Fails if the handler grows a separate message for "exists but is not ready" -- that
    turns `/player/{slug}` into a confirmation channel for guessed slugs, which is the
    one thing an 82-bit slug is protecting.
    """
    guide = await make_guide(status=GuideStatus.ENRICHED)

    existing = await client.get(f"/player/{guide.public_slug}")
    missing = await client.get("/player/nosuchslug12345")

    assert existing.status_code == missing.status_code == 404
    assert existing.json() == missing.json(), (existing.json(), missing.json())
    # SEC5: the claim is now scoped to status, body and headers, so the headers are
    # asserted rather than assumed. `date` is the clock and is excluded.
    volatile = {"date"}
    assert {name: value for name, value in existing.headers.items() if name not in volatile} == {
        name: value for name, value in missing.headers.items() if name not in volatile
    }


async def test_a_slug_outside_the_public_charset_never_reaches_a_query(client: AsyncClient) -> None:
    """`PUBLIC_SLUG_PATTERN` is a charset contract on a routed value (D-014.3).

    Fails if the path parameter is accepted as a free `str`: the pattern is what keeps
    `../..`, whitespace and case variants out of the one string this service
    interpolates into a public route.

    **The original `in (404, 422)` is kept and is now the weaker half** (SEC6). It cannot
    distinguish a slug the pattern refused from a slug that reached a query and matched
    no row, which is what the test's own name claims. The two tests below are the halves
    that can: an exact status, and a repository that explodes if it is ever called.
    """
    for slug in ("UPPERCASE", "has spaces", "..", "short"):
        response = await client.get("/player/" + slug.replace(" ", "%20"))
        assert response.status_code in (404, 422), (slug, response.status_code)


@pytest.mark.parametrize(
    "slug", ["UPPERCASE", "has%20spaces", "short", "a" * 33, "sl.ug12345", "under_score"]
)
async def test_a_slug_outside_the_public_charset_is_refused_with_422(
    client: AsyncClient, slug: str
) -> None:
    """SEC6's first half: an exact status, not a set that a missing row also satisfies.

    Red if `pattern=PUBLIC_SLUG_PATTERN` is deleted from the path parameter -- every one
    of these then reaches `get_by_slug`, matches nothing and answers 404, which the
    original assertion accepted.
    """
    response = await client.get("/player/" + slug)

    assert response.status_code == 422, (slug, response.status_code, response.text)


async def test_a_slug_outside_the_public_charset_is_refused_before_any_query_runs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEC6's second half, and the half the test's name always claimed.

    The same technique `test_upload.py` uses on `Request.stream`: make the only door to
    the database explode, so "no query ran" is observed rather than inferred from a
    status code that a missing row produces too.

    Red if the pattern is removed: `get_by_slug` is then called and the probe fails with
    its own sentence rather than with a status mismatch.
    """

    async def forbidden(self: object, slug: str) -> None:
        raise AssertionError(f"a slug outside the public charset reached a query: {slug!r}")

    monkeypatch.setattr(GuideRepository, "get_by_slug", forbidden)

    for slug in ("UPPERCASE", "has%20spaces", "short", "a" * 33):
        response = await client.get("/player/" + slug)
        assert response.status_code == 422, (slug, response.status_code, response.text)


# ---------------------------------------------------------------------------
# SEC3 -- a QR code's route is cacheable, and the work it does is bounded.
# ---------------------------------------------------------------------------


async def test_a_published_guide_is_served_with_an_etag_and_a_cache_control(
    client: AsyncClient, db: AsyncSession, make_drafted_guide: GuideFactory, blob_root: Path
) -> None:
    """Red if either header is dropped: every scan of a printed code is then a full
    re-serialisation of the stored JSONB, on a route nobody has to authenticate for."""
    guide = await make_drafted_guide()
    async with db.begin():
        await publish_guide(db, guide.id, LocalBlobStore(blob_root))

    response = await client.get(f"/player/{guide.public_slug}")

    assert response.status_code == 200, response.text
    assert response.headers["etag"].startswith('"'), response.headers
    assert "max-age" in response.headers["cache-control"], response.headers


async def test_a_repeat_read_with_the_etag_is_a_304_with_no_body(
    client: AsyncClient, db: AsyncSession, make_drafted_guide: GuideFactory, blob_root: Path
) -> None:
    """Red if `If-None-Match` is ignored: the second scan costs the same as the first."""
    guide = await make_drafted_guide()
    async with db.begin():
        await publish_guide(db, guide.id, LocalBlobStore(blob_root))
    first = await client.get(f"/player/{guide.public_slug}")

    second = await client.get(
        f"/player/{guide.public_slug}", headers={"If-None-Match": first.headers["etag"]}
    )

    assert second.status_code == 304, second.text
    assert not second.content
    assert second.headers["etag"] == first.headers["etag"]


async def test_a_304_for_a_drafted_guide_runs_no_stage_output_query(
    client: AsyncClient, make_drafted_guide: GuideFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The point of the ETag, stated as work avoided rather than as a status code.

    An unpublished `DRAFTED` guide is assembled live: four unbounded list queries and a
    whole `GuideDocument` built and validated, per request, on the route a QR code points
    at. Red if the validator is computed after the assembly -- `list_pages` then runs and
    the probe fails with its own sentence.
    """
    guide = await make_drafted_guide()
    first = await client.get(f"/player/{guide.public_slug}")
    assert first.status_code == 200, first.text

    async def forbidden(self: object, guide_id: object) -> None:
        raise AssertionError("a conditional request assembled the document anyway")

    monkeypatch.setattr(StageOutputRepository, "list_pages", forbidden)

    second = await client.get(
        f"/player/{guide.public_slug}", headers={"If-None-Match": first.headers["etag"]}
    )

    assert second.status_code == 304, second.text


async def test_the_etag_changes_when_a_new_version_is_published(
    client: AsyncClient, db: AsyncSession, make_drafted_guide: GuideFactory, blob_root: Path
) -> None:
    """A stale cache on a printed code is the failure versioning exists to prevent.

    Red if the ETag is derived from the slug or the guide id -- both survive a
    re-publish, so a scanner would hold version 1 forever.
    """
    blobs = LocalBlobStore(blob_root)
    guide = await make_drafted_guide(instruction="First")
    async with db.begin():
        await publish_guide(db, guide.id, blobs)
    first = await client.get(f"/player/{guide.public_slug}")

    outputs = StageOutputRepository(db)
    async with db.begin():
        regions = await outputs.list_regions(guide.id)
    async with db.begin():
        await outputs.replace(
            guide.id,
            GuideStatus.SEGMENTED,
            StageOutput(
                rows=[
                    Step(
                        guide_id=guide.id,
                        ordinal=ordinal,
                        instruction_text=f"Second {ordinal}",
                        region_ids=[region.id],
                    )
                    for ordinal, region in enumerate(regions, start=1)
                ]
            ),
        )
    async with db.begin():
        await publish_guide(db, guide.id, blobs)

    second = await client.get(f"/player/{guide.public_slug}")

    assert second.headers["etag"] != first.headers["etag"]
    conditional = await client.get(
        f"/player/{guide.public_slug}", headers={"If-None-Match": first.headers["etag"]}
    )
    assert conditional.status_code == 200, "a stale validator was honoured as fresh"


async def test_a_404_carries_no_etag_and_is_not_cached(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """Red if the headers are set before the guard: a cached 404 on a printed code
    outlives the reviewer's approval that would have fixed it."""
    guide = await make_guide(status=GuideStatus.ENRICHED)

    response = await client.get(f"/player/{guide.public_slug}")

    assert response.status_code == 404
    assert "etag" not in response.headers, response.headers


async def test_the_player_response_carries_no_pipeline_internals(
    client: AsyncClient, db: AsyncSession, make_drafted_guide: GuideFactory
) -> None:
    """The document is a narrow public contract (D-023 consequence 2).

    Fails if the handler starts returning rows instead of the document: blob keys, page
    sizes, bounding boxes and every id below the guide would become public.
    """
    guide = await make_drafted_guide()
    async with db.begin():
        pages = await StageOutputRepository(db).list_pages(guide.id)
        stored = await GuideRepository(db).get(guide.id)
    assert stored is not None

    body = (await client.get(f"/player/{guide.public_slug}")).text

    assert stored.source_blob_key not in body
    for page in pages:
        assert str(page.id) not in body
        assert "width_px" not in body
