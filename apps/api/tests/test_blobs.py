"""`GET /blobs/{key}`: the route that stops every image URL being a 404 (P0-13).

**The defect this closes was invisible to every test that existed.** `LocalBlobStore.url`
returns `/blobs/<digest>`, `assemble_document` puts that string into every
`DocumentStep.image_urls`, `test_player.py` asserts `all(step["image_urls"] ...)` -- and
nothing served the address. Three tests were green over a document whose every picture
was a 404. That is this repository's recurring defect class (HANDOFF.md section 5)
exactly: asserting that a URL was *emitted*, never that it *resolves*. So the probes
below fetch the URL out of a real document and assert on the bytes that come back.

**The security probes are about this route specifically.** The M3 sweep's L4 finding
deferred security headers on the grounds that no uploaded-derived bytes were served on
this origin. This route is where that becomes false, so `nosniff` and the allow-listed
content type are asserted, and a blob that is not an allow-listed image is asserted to
arrive as an attachment.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_api.routers.blobs import ALLOWED_IMAGE_TYPES, OCTET_STREAM, sniff_content_type
from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.domain import (
    PAGE_CONTENT_TYPE,
    Guide,
    GuideStatus,
    Page,
    generate_public_slug,
)
from stepkit_core.ports import BlobRef
from stepkit_core.store.repositories import GuideRepository, StageOutput, StageOutputRepository

pytestmark = pytest.mark.integration

GuideFactory = Callable[..., Awaitable[Guide]]

#: A one-pixel PNG. Written out rather than generated so the probe does not depend on
#: Pillow agreeing with the sniffer about what it emits.
PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082"
)


async def _reference_as_a_page_image(db: AsyncSession, key: str) -> None:
    """Make `key` reachable, by writing the row that makes any key reachable (D-036).

    `GET /blobs/{key}` serves a digest only while some `pages.image_blob_key` names it,
    so bytes written straight into the store are unreachable however they are labelled.
    The three probes below are about *labelling* -- the content type, `nosniff`,
    `Content-Disposition`, the `ETag` and the 304 -- so this row is the vehicle that
    gets the bytes as far as the handler, and never the subject. It is written through
    the repository the rasterize stage writes through, so it is the same row.

    A page whose image is HTML is not a state the pipeline produces. It is exactly the
    state the attachment branch exists for, and arranging it here is what keeps that
    branch observed through the route rather than through a unit test of the sniffer.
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


async def test_every_image_url_in_a_document_actually_serves_bytes(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """The whole point of the task, asserted end to end.

    This test fails if the `/blobs/{key}` route is unmounted: before it existed, every
    URL below returned 404 while `/player/{slug}` returned 200 and every existing
    assertion about `image_urls` stayed green.
    """
    guide = await make_drafted_guide(pages=3)

    document = (await client.get(f"/player/{guide.public_slug}")).json()

    urls = [url for step in document["steps"] for url in step["image_urls"]]
    assert len(urls) == 3, urls
    for url in urls:
        blob = await client.get(url)
        assert blob.status_code == 200, f"{url} -> {blob.status_code}"
        assert blob.content, url


async def test_a_png_is_served_with_its_own_content_type_and_nosniff(
    client: AsyncClient, blob_root: Path, db: AsyncSession
) -> None:
    """M3 SEC L4, on the route that made it real.

    Red if `X-Content-Type-Options` is dropped, and red if the content type is taken from
    anywhere other than the bytes.

    The bytes are a one-pixel PNG written straight into the store and then named by a
    page row, because D-036 makes an unreferenced digest unreachable: the row is how
    this blob reaches the handler whose labelling is under test.
    """
    ref = await LocalBlobStore(blob_root).put(PNG_1PX, PAGE_CONTENT_TYPE)
    await _reference_as_a_page_image(db, ref.key)

    response = await client.get(f"/blobs/{ref.key}")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "content-disposition" not in response.headers
    assert response.content == PNG_1PX


async def test_bytes_that_are_not_an_allow_listed_image_arrive_as_an_attachment(
    client: AsyncClient, blob_root: Path, db: AsyncSession
) -> None:
    """A page image that is not an image must not be offered to a browser to render.

    Scope (D-036) now keeps the uploaded source PDF off this route entirely -- it is no
    longer *reachable*, which is stronger than being correctly labelled, and
    `test_blob_scope.py` is where that is proven. This probe covers what scope cannot:
    a digest a page row *does* name, whose bytes are not an allow-listed image. That
    happens whenever the rasterizer's output is not what it should be, and it is the
    last line between a stored blob and a content-sniffing browser.

    The body is HTML on purpose: it is the shape that turns a content-sniffing browser
    into a stored-XSS vector on this origin.
    """
    hostile = b"<html><body><script>alert(document.domain)</script></body></html>"
    ref = await LocalBlobStore(blob_root).put(hostile, "text/html")
    await _reference_as_a_page_image(db, ref.key)

    response = await client.get(f"/blobs/{ref.key}")

    assert response.status_code == 200
    assert response.headers["content-type"] == OCTET_STREAM
    assert response.headers["content-disposition"] == "attachment"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"<html><script>x</script>", id="html"),
        pytest.param(b"%PDF-1.7\n", id="pdf"),
        pytest.param(b"GIF89a", id="gif-is-not-allow-listed"),
        pytest.param(b"", id="empty"),
        pytest.param(b"\x89PNG", id="truncated-png-signature"),
        pytest.param(b"RIFF\x00\x00\x00\x00WAVE", id="riff-but-not-webp"),
    ],
)
def test_the_sniffer_names_an_image_type_only_for_an_allow_listed_image(data: bytes) -> None:
    """The allow-list is the control; the magic numbers are only how it is read.

    Red if `sniff_content_type` ever falls back to anything renderable.
    """
    assert sniff_content_type(data) == OCTET_STREAM, data[:16]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(PNG_1PX, "image/png", id="png"),
        pytest.param(b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg", id="jpeg"),
        pytest.param(b"RIFF\x24\x00\x00\x00WEBPVP8 ", "image/webp", id="webp"),
    ],
)
def test_the_three_allow_listed_types_are_recognised(data: bytes, expected: str) -> None:
    assert sniff_content_type(data) == expected
    assert expected in ALLOWED_IMAGE_TYPES


async def test_a_traversal_attempt_is_the_same_404_as_a_key_that_was_never_stored(
    client: AsyncClient, blob_root: Path
) -> None:
    """The charset guard is `LocalBlobStore._path`'s, and this proves it is reached.

    A file is planted one directory *above* the blob root and named by a key that would
    reach it through `..`. If the route ever joined the key itself, the response would
    carry those bytes. It must instead be byte-identical to the 404 for a well-formed
    digest nobody ever stored.
    """
    _plant_a_file_above_the_blob_root(blob_root)

    missing = await client.get(f"/blobs/{'a' * 64}")
    # One path segment, so routing is not what refuses it: the key reaches the store.
    traversal = await client.get("/blobs/..%5Csecret.txt")

    assert missing.status_code == 404
    assert traversal.status_code == 404, traversal.text
    assert traversal.json() == missing.json()
    assert b"never be served" not in traversal.content
    # The store's guard is what refused it, not a route-level pattern that would have
    # answered 422 and said so.
    assert traversal.headers.get("content-type") == missing.headers.get("content-type")


def _plant_a_file_above_the_blob_root(blob_root: Path) -> None:
    """A file one directory up, named by the target of the traversal attempt below.

    Synchronous and separate so the blocking filesystem calls do not sit in an async
    test body (ASYNC240).
    """
    blob_root.mkdir(parents=True, exist_ok=True)
    secret = blob_root.parent / "secret.txt"
    secret.write_bytes(b"this must never be served")
    assert secret.exists(), "the planted file must exist or this test proves nothing"


def test_the_store_refuses_a_non_digest_key_before_it_becomes_a_path(blob_root: Path) -> None:
    """The guard this route leans on, read through the store's public surface (D-015.4).

    Red if `_path`'s `re.fullmatch` is removed: `../secret.txt` would then resolve to a
    path outside the root instead of raising. `model_construct` is the shape an
    unvalidated key presents, which is exactly what the route hands the store.
    """
    store = LocalBlobStore(blob_root)
    ref = BlobRef.model_construct(key="../secret.txt", content_type="image/png")

    with pytest.raises(ValueError, match="not a sha-256 hex digest"):
        store.url(ref)


async def test_a_repeat_scan_is_answered_304_and_the_key_is_the_validator(
    client: AsyncClient, blob_root: Path, db: AsyncSession
) -> None:
    """The key is a content hash, so the body under it can never change.

    Red if the `ETag` stops being derived from the key, and red if the conditional
    branch is removed.

    The page row is the arrangement D-036 requires for the bytes to be served at all;
    the validator and the 304 are what this observes.
    """
    ref = await LocalBlobStore(blob_root).put(PNG_1PX, PAGE_CONTENT_TYPE)
    await _reference_as_a_page_image(db, ref.key)

    first = await client.get(f"/blobs/{ref.key}")
    again = await client.get(f"/blobs/{ref.key}", headers={"If-None-Match": first.headers["etag"]})

    assert first.headers["etag"] == f'"{ref.key}"'
    assert "immutable" in first.headers["cache-control"]
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers["x-content-type-options"] == "nosniff"
