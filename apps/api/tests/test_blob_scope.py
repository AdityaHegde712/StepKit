"""`GET /blobs/{key}` serves page images and nothing else (M4 sweep, finding 1).

**The defect.** The route served *any* key in `LocalBlobStore`, not only keys a
published document reaches. The key is a sha-256, so the namespace is not enumerable --
but it is a confirmation oracle, and the sweep used it to pull the original uploaded
**PDF** back whole out of `guides.source_blob_key`:

    HTTP/1.1 200 OK
    content-disposition: attachment
    content-type: application/octet-stream
    content-length: 42875
    %PDF-1.7

For a public IKEA manual that is nothing. The moment this ingests something a user
considers private it is a disclosure with no access check in front of it: anyone holding
a copy of a document can compute its digest, learn whether it was uploaded here, and
then retrieve it.

**Why the existing probes did not catch it.**
`test_bytes_that_are_not_an_allow_listed_image_arrive_as_an_attachment` is about
*labelling* -- D-032.1 reasons only about how such a blob is dressed, never about
whether it should be reachable at all. It stores a hostile blob and asserts the browser
is told not to render it. The bytes still arrive.

**Every test here asserts a real page image still returns 200 in the same test.** "A bad
key 404s" is green when *everything* 404s, the demo's eight images included, which is
this repository's recurring defect class (HANDOFF.md section 8) wearing a security hat.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_api.deps import MAX_CONCURRENT_PUBLIC_READS
from stepkit_api.routers import blobs as blobs_module
from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.domain import Guide, GuideStatus, Page, generate_public_slug
from stepkit_core.store.repositories import GuideRepository, StageOutput, StageOutputRepository

pytestmark = pytest.mark.integration

GuideFactory = Callable[..., Awaitable[Guide]]

#: A well-formed digest that was never stored. The reference refusal every other refusal
#: on this route has to be indistinguishable from.
NEVER_STORED = "a" * 64

#: A well-formed digest a page row names and the filesystem does not have. It is the only
#: input that still reaches the *store's* refusal now that the scope check runs first,
#: which is what makes it the comparator the other refusals have to match.
REFERENCED_BUT_ABSENT = "c" * 64

#: A one-pixel PNG, written out rather than generated so the probe does not depend on
#: Pillow agreeing with the sniffer about what it emits. `make_drafted_guide` stores
#: plain text under its page keys, which sniffs as `application/octet-stream` -- fine for
#: scope, useless for asserting that an image is labelled like an image.
PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082"
)

#: `date` moves between two requests and `content-length` is already covered by the body
#: comparison. Everything else must match, because D-026's indistinguishability rule is
#: about headers too (D-033.6) and a header that differed would rebuild the oracle one
#: layer up.
VOLATILE_HEADERS = frozenset({"date", "server"})


def _comparable(headers: object) -> dict[str, str]:
    items = dict(headers)  # type: ignore[call-overload]
    return {key: value for key, value in items.items() if key.lower() not in VOLATILE_HEADERS}


async def _reference_as_a_page_image(db: AsyncSession, key: str) -> None:
    """Write the row that makes a digest reachable, through the stage's own repository.

    Used to arrange the two inputs the pipeline never produces: a referenced digest
    whose file is missing, and a referenced digest whose bytes are a real PNG.
    """
    guide = Guide(
        source_filename="manual.pdf",
        source_blob_key="b" * 64,
        public_slug=generate_public_slug(),
    )
    page = Page(guide_id=guide.id, ordinal=1, width_px=1700, height_px=2200, image_blob_key=key)
    async with db.begin():
        await GuideRepository(db).create(guide)
        await StageOutputRepository(db).replace(
            guide.id, GuideStatus.RASTERIZED, StageOutput(rows=[page])
        )


async def _first_image_url(client: AsyncClient, guide: Guide) -> str:
    """One real image URL out of a real document, fetched the way a player fetches it."""
    document = (await client.get(f"/player/{guide.public_slug}")).json()
    urls = [url for step in document["steps"] for url in step["image_urls"]]
    assert urls, "the document carries no image URLs, so this test would prove nothing"
    return str(urls[0])


async def test_the_uploaded_pdf_is_unreachable_while_the_pages_it_produced_are_served(
    client: AsyncClient,
    db: AsyncSession,
    make_pdf: Callable[..., bytes],
    make_drafted_guide: GuideFactory,
    blob_files: Callable[[], list[Path]],
) -> None:
    """The sweep's exact exploit, and the thing closing it must not cost.

    A real upload, so `guides.source_blob_key` is a real digest of real stored bytes --
    the same shape the sweep used, not a hand-placed blob. The file is asserted to be
    **on disk** before it is asserted to be unreachable, because a 404 for a blob that
    was never stored proves nothing about scope.

    This test fails if the scope check in `read_blob` is reverted: the PDF comes back
    200 with `%PDF` in the body.
    """
    pdf = make_pdf()
    accepted = await client.post("/guides", files={"file": ("manual.pdf", pdf, "application/pdf")})
    guide_id = uuid.UUID(str(accepted.json()["guide_id"]))
    async with db.begin():
        uploaded = await GuideRepository(db).get(guide_id)
    assert uploaded is not None
    on_disk = [path for path in blob_files() if path.name == uploaded.source_blob_key]
    assert on_disk and on_disk[0].read_bytes() == pdf, (
        "the source PDF is not in the blob store, so a 404 for it would prove nothing"
    )
    served = await make_drafted_guide(pages=3)

    source = await client.get(f"/blobs/{uploaded.source_blob_key}")
    image = await client.get(await _first_image_url(client, served))

    assert source.status_code == 404, source.status_code
    assert b"%PDF" not in source.content, "the uploaded PDF is still being served"
    # Not vacuous: the same route, in the same test, still serves what a player needs.
    assert image.status_code == 200, image.status_code
    assert image.content, "a real page image came back empty"


async def test_every_refusal_this_route_has_is_one_indistinguishable_404(
    client: AsyncClient,
    db: AsyncSession,
    blob_root: Path,
    make_drafted_guide: GuideFactory,
) -> None:
    """Three inputs, two code paths, one answer.

    If any refusal differed in status, body or headers, the route would still answer
    "yes, that digest is here" -- the confirmation oracle rebuilt one layer up, which
    is exactly what D-026.4 refuses on `/player/{slug}` for the slug.

    **Comparing the unreferenced key only against a never-stored one proves nothing**,
    and the first version of this test did exactly that: with the scope check running
    first, a never-stored digest is refused *by the scope check too*, so the comparison
    was one branch against itself and a distinct sentence on that branch stayed green
    when planted. The comparator that makes it bite is `REFERENCED_BUT_ABSENT` -- a
    digest a page row names and the filesystem does not have, which is the only input
    left that reaches the store's own `OSError` refusal. The malformed key is covered
    by `test_blobs.py::test_a_traversal_attempt_...`, whose arrangement is unchanged.

    **`%00` is here because the first version of this fix answered it 500.** A NUL byte
    is the one character Postgres `text` cannot hold, so asyncpg raised on the bound
    parameter and the route handed a stranger a distinguishable refusal -- the oracle
    rebuilt one layer up by a change made to close it. Red if
    `page_image_is_referenced` stops being total for any `str`.

    This test fails if the scope check raises anything other than the route's own
    `NOT_FOUND_DETAIL` with the route's own status -- a 403, a distinct sentence, or a
    header set computed before the refusal each turn it red. Planted and observed.
    """
    orphan = await LocalBlobStore(blob_root).put(b"stored, and referenced by nothing", "text/plain")
    await _reference_as_a_page_image(db, REFERENCED_BUT_ABSENT)
    served = await make_drafted_guide(pages=2)
    assert not (blob_root / REFERENCED_BUT_ABSENT).exists(), (
        "the comparator must be absent from disk or it does not reach the store's refusal"
    )

    unreferenced = await client.get(f"/blobs/{orphan.key}")
    never_stored = await client.get(f"/blobs/{NEVER_STORED}")
    nul_byte = await client.get("/blobs/%00")
    store_refused = await client.get(f"/blobs/{REFERENCED_BUT_ABSENT}")
    image = await client.get(await _first_image_url(client, served))

    for refusal in (unreferenced, never_stored, nul_byte):
        assert refusal.status_code == store_refused.status_code == 404
        assert refusal.content == store_refused.content
        assert _comparable(refusal.headers) == _comparable(store_refused.headers)
    assert image.status_code == 200, image.status_code


async def test_a_page_image_is_served_from_the_row_that_references_it_and_not_from_disk(
    client: AsyncClient,
    blob_root: Path,
    make_drafted_guide: GuideFactory,
) -> None:
    """The mechanism, observed: presence on disk is no longer sufficient.

    Two blobs with identical bytes-on-disk status, one named by a `pages.image_blob_key`
    row and one not. The only thing separating them is the row, so this is the scope
    check being watched rather than inferred.

    This test fails if the lookup is widened to any other column -- pointing it at
    `guides.source_blob_key`, for instance, flips both assertions at once.
    """
    served = await make_drafted_guide(pages=1)
    image_url = await _first_image_url(client, served)
    referenced_key = image_url.rsplit("/", 1)[-1]
    twin = await LocalBlobStore(blob_root).put(b"identical in every way but the row", "image/png")
    assert (blob_root / referenced_key).is_file() and (blob_root / twin.key).is_file(), (
        "both blobs must be on disk or this test compares nothing"
    )

    referenced = await client.get(f"/blobs/{referenced_key}")
    unreferenced = await client.get(f"/blobs/{twin.key}")

    assert referenced.status_code == 200
    assert unreferenced.status_code == 404


async def test_the_public_read_bound_never_exceeds_the_pool_every_read_now_draws_from(
    client: AsyncClient, app: FastAPI, make_drafted_guide: GuideFactory
) -> None:
    """Sixteen slots over fifteen connections was safe only while blobs needed none.

    `MAX_CONCURRENT_PUBLIC_READS` is now fifteen, one per pooled connection. This
    asserts the relation the comment in `deps.py` now claims, so the two cannot drift:
    the bound may not exceed the pool, because a refusal a caller can read beats a
    pool queue nobody can see.

    Fails if `MAX_CONCURRENT_PUBLIC_READS` is raised back to sixteen without the pool
    being widened to match. Planted and observed.
    """
    guide = await make_drafted_guide(pages=1)
    pool = app.state.resources.engine.pool
    overflow = getattr(pool, "_max_overflow", None)
    assert isinstance(overflow, int), (
        "the pool no longer reports its overflow; this test cannot see the capacity it bounds"
    )
    capacity = pool.size() + overflow

    image = await client.get(await _first_image_url(client, guide))

    assert image.status_code == 200
    assert capacity >= MAX_CONCURRENT_PUBLIC_READS, (
        f"{MAX_CONCURRENT_PUBLIC_READS} public readers may each need a connection from a "
        f"pool of {capacity}. Every public read route now queries the database."
    )


async def test_the_scope_query_hands_its_connection_back_before_the_body_is_built(
    client: AsyncClient,
    app: FastAPI,
    make_drafted_guide: GuideFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow reader holds a slot and not a connection, watched rather than asserted.

    The handler's `async with db.begin()` closes before the response object exists, so
    at the moment `_BlobFileResponse` is constructed the pool must be idle. Counting
    checkouts *after* the request is over would be green whatever the handler did --
    the session dependency's teardown closes everything either way -- so the count is
    taken at the one instant that distinguishes the two designs.

    Red if the transaction is left open across the response: planted by replacing the
    `async with` with a bare `await db.begin()`, and the count reads 1.
    """
    guide = await make_drafted_guide(pages=1)
    image_url = await _first_image_url(client, guide)
    pool = app.state.resources.engine.pool
    checked_out_at_build: list[int] = []

    class _Observed(blobs_module._BlobFileResponse):
        def __init__(self, *args: object, **kwargs: object) -> None:
            checked_out_at_build.append(pool.checkedout())
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(blobs_module, "_BlobFileResponse", _Observed)

    image = await client.get(image_url)

    assert image.status_code == 200
    assert checked_out_at_build == [0], (
        f"the handler still held {checked_out_at_build} connection(s) when it built the "
        "response, so a slow reader occupies a pooled connection for the whole transfer"
    )


async def test_a_referenced_png_is_still_labelled_as_one_now_that_scope_runs_first(
    client: AsyncClient, db: AsyncSession, blob_root: Path
) -> None:
    """Scope is the new control; D-032.1's labelling is the old one and both must hold.

    A real one-pixel PNG, named by a page row, so the sniffer has something to recognise
    -- `make_drafted_guide` stores plain text under its page keys, and a test that read
    its headers could not tell `image/png` from `application/octet-stream`.

    Red if the allow-list stops naming PNG (`content-type`, and the `attachment` that
    comes with anything unrecognised), and red if the `ETag` stops being the key. Both
    planted and observed.

    **`x-content-type-options` is asserted but is not evidence about this route.**
    `SecurityHeadersMiddleware` (D-033.7) sets it on every response, so deleting it from
    `_blob_headers` leaves this green -- planted, and it stayed green. The assertion
    documents the property the response must carry; the route's own copy of the header
    has no probe that can fail, and that is recorded rather than papered over.
    """
    ref = await LocalBlobStore(blob_root).put(PNG_1PX, "image/png")
    await _reference_as_a_page_image(db, ref.key)

    response = await client.get(f"/blobs/{ref.key}")

    assert response.status_code == 200
    assert response.content == PNG_1PX
    assert response.headers["content-type"] == "image/png"
    assert "content-disposition" not in response.headers
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["etag"] == f'"{ref.key}"'
    assert "immutable" in response.headers["cache-control"]
