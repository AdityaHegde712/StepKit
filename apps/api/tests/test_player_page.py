"""`GET /g/{slug}`: the server-rendered player page (P0-13, D-032).

**The test this file exists to not be.** "The page contains an `<img>` tag" stays green
when every image on it is a 404, which was the live defect on the night this was written.
So the probe here reads the `src` out of the rendered page, fetches it from the same
service, and asserts on the bytes. Whether a browser *paints* it is Playwright's job and
is asserted on `naturalWidth` there, not here.

**Escaping is asserted on the value, not on the function.** `source_filename` comes off an
anonymous upload and `instruction` becomes VLM output in Phase 2. A test that called
`html.escape` and compared would be testing the standard library; the probe below uploads
a guide whose filename is a `<script>` tag and asserts the rendered bytes contain no
executable form of it.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_api.player_html import (
    NO_INSTRUCTION_PLACEHOLDER,
    NO_STEPS_BODY,
    NOT_FOUND_BODY,
    render_guide_page,
)
from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.domain import (
    PAGE_CONTENT_TYPE,
    BBox,
    DocumentStep,
    Guide,
    GuideDocument,
    GuideStatus,
    Page,
    Region,
    RegionKind,
    Step,
    generate_public_slug,
)
from stepkit_core.pipeline.draft import publish_guide
from stepkit_core.store.repositories import (
    GuideRepository,
    StageOutput,
    StageOutputRepository,
)

pytestmark = pytest.mark.integration

GuideFactory = Callable[..., Awaitable[Guide]]

FULL_PAGE = BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0)

SRC = re.compile(r'<img[^>]*\ssrc="([^"]+)"')


async def test_the_page_is_html_and_its_first_paint_carries_step_one(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """AC1: server-rendered, no spinner, no client fetch for content.

    Red if the route returns JSON, and red if the markup arrives with every step hidden
    and a script left to reveal one.
    """
    guide = await make_drafted_guide(instruction="Fit the shelf", pages=3)

    response = await client.get(f"/g/{guide.public_slug}")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/html")
    body = response.text
    assert 'data-step="1"' in body
    assert 'data-total="3"' in body
    assert "Fit the shelf 1" in body
    # Exactly one visible step: the other two carry `hidden`.
    assert body.count('<section class="step"') == 3
    assert body.count(" hidden>") == 2, body.count(" hidden>")


async def test_every_picture_the_page_points_at_is_served_by_this_service(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """The defect class this project keeps repeating (HANDOFF.md section 5).

    Red if `/blobs/{key}` is unmounted, which is the state the owner's scan was in: the
    page would still contain three `<img>` tags and every one of them would 404.
    """
    guide = await make_drafted_guide(pages=3)

    body = (await client.get(f"/g/{guide.public_slug}")).text

    sources = SRC.findall(body)
    assert len(sources) == 3, sources
    for src in sources:
        blob = await client.get(src)
        assert blob.status_code == 200, f"{src} -> {blob.status_code}"
        assert blob.content, src


async def test_a_script_tag_in_the_source_filename_renders_inert(
    client: AsyncClient, db: AsyncSession, blob_root: Path
) -> None:
    """`source_filename` is attacker-controlled: it comes off the upload.

    Red if any interpolation in `player_html` stops going through `html.escape`. The
    assertion is on the rendered bytes rather than on the escaping function, because the
    question is whether a browser would execute it.
    """
    # No `/` in it: `Guide.source_filename` already refuses a path separator, so the
    # payload that actually survives an upload is an unclosed tag with an attribute --
    # which is also the one that needs the quote escaped as well as the angle brackets.
    hostile = '"><img src=x onerror=alert(1)>.pdf'
    guide = await _drafted(db, blob_root, source_filename=hostile)

    body = (await client.get(f"/g/{guide.public_slug}")).text

    assert "<img src=x" not in body
    assert "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;.pdf" in body


async def test_a_hostile_instruction_renders_inert(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """`instruction` is `None` today and VLM output in Phase 2 -- a model's rendering of
    bytes out of a stranger's PDF. Red if the instruction stops being escaped."""
    guide = await make_drafted_guide(instruction="<img src=x onerror=alert(1)>")

    body = (await client.get(f"/g/{guide.public_slug}")).text

    assert "<img src=x" not in body
    assert "&lt;img src=x onerror=alert(1)&gt; 1" in body


async def test_a_step_with_no_instruction_shows_a_placeholder_and_not_the_word_none(
    client: AsyncClient, db: AsyncSession, blob_root: Path
) -> None:
    """Phase 0 has no enricher (D-027), so every `instruction` is `null`.

    Red if the renderer interpolates the value without the `None` branch: the page would
    read `None` under every picture.
    """
    guide = await _drafted(db, blob_root, source_filename="unenriched.pdf")

    body = (await client.get(f"/g/{guide.public_slug}")).text

    assert NO_INSTRUCTION_PLACEHOLDER in body
    assert ">None<" not in body


@pytest.mark.parametrize("step", [1, 2, 3])
async def test_the_step_query_parameter_selects_the_step_the_server_renders(
    client: AsyncClient, make_drafted_guide: GuideFactory, step: int
) -> None:
    """AC6's server half. Red if `?step=` is ignored and the page always opens at 1."""
    guide = await make_drafted_guide(instruction="Do", pages=3)

    response = await client.get(f"/g/{guide.public_slug}?step={step}")
    body = response.text

    assert f'data-step="{step}"' in body
    assert f"Do {step}" in body
    assert f">{step} / 3<" in body


@pytest.mark.parametrize("raw", ["0", "99", "-4", "abc", "", "1e3", "2; DROP TABLE guides"])
async def test_an_unreadable_step_parameter_renders_a_page_rather_than_an_error(
    client: AsyncClient, make_drafted_guide: GuideFactory, raw: str
) -> None:
    """This address is printed on furniture and typed by hand.

    Red if the parameter is typed as an `int` query field: FastAPI would answer 422 with
    a pydantic error list for four of these.
    """
    guide = await make_drafted_guide(pages=2)

    response = await client.get(f"/g/{guide.public_slug}?step={raw}")

    assert response.status_code == 200, response.text
    assert re.search(r'data-step="[12]"', response.text), response.text[:400]


def test_a_guide_with_no_steps_renders_an_empty_state() -> None:
    """`GuideDocument` permits an empty step tuple and a stored version can carry one.

    Rendered directly, because the assembler refuses to *build* one -- the renderer still
    has to answer for the payload a `guide_versions` row could hold. Red if
    `render_guide_page` indexes into `steps` before checking it is non-empty.
    """
    document = GuideDocument(
        guide_id=uuid.uuid4(),
        public_slug=generate_public_slug(),
        source_filename="empty.pdf",
        created_at=_now(),
        steps=(),
    )

    body = render_guide_page(document, 1)

    assert NO_STEPS_BODY in body
    assert "<img" not in body


def test_a_step_with_no_pictures_says_so_rather_than_rendering_a_broken_image() -> None:
    """A `DocumentStep` may legally carry an empty `image_urls`.

    Red if the renderer emits `<img src="">`, which a browser resolves against the page
    and requests, producing a second hit on this route.
    """
    document = GuideDocument(
        guide_id=uuid.uuid4(),
        public_slug=generate_public_slug(),
        source_filename="pictureless.pdf",
        created_at=_now(),
        steps=(DocumentStep(ordinal=1, instruction="Turn it over", image_urls=()),),
    )

    body = render_guide_page(document, 1)

    assert "<img" not in body
    assert "No picture for this step." in body


@pytest.mark.parametrize(
    "status",
    [s for s in GuideStatus if s not in (GuideStatus.DRAFTED, GuideStatus.PUBLISHED)],
)
async def test_an_unservable_guide_gets_the_same_page_as_a_slug_that_names_nothing(
    client: AsyncClient, make_guide: GuideFactory, status: GuideStatus
) -> None:
    """D-001 ships no authentication, so the slug is the only secret (D-026).

    Red if the page says which refusal it is -- "this guide is still processing" would
    confirm a guess and turn an 82-bit slug into a search space with an oracle on it.
    """
    guide = await make_guide(status=status)

    unready = await client.get(f"/g/{guide.public_slug}")
    nothing = await client.get(f"/g/{generate_public_slug()}")

    assert unready.status_code == 404
    assert nothing.status_code == 404
    assert unready.text == nothing.text
    assert NOT_FOUND_BODY in unready.text
    assert unready.headers["content-type"] == nothing.headers["content-type"]
    assert "etag" not in unready.headers


async def test_the_json_route_still_answers_at_its_own_path_unchanged(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """The QR codes already issued encode `/player/{slug}`, and its tests pin it.

    Red if the HTML route is mounted over the JSON one, or if the refactor that shares
    the resolver changed what the JSON route returns.
    """
    guide = await make_drafted_guide(instruction="Fit", pages=2)

    json_response = await client.get(f"/player/{guide.public_slug}")
    html_response = await client.get(f"/g/{guide.public_slug}")

    assert json_response.headers["content-type"].startswith("application/json")
    assert json_response.json()["public_slug"] == guide.public_slug
    assert html_response.headers["content-type"].startswith("text/html")
    # Different bodies at different addresses must never share a validator.
    assert json_response.headers["etag"] != html_response.headers["etag"]


async def test_a_repeat_visit_to_the_same_step_is_answered_304(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """A printed address is loaded more than once. Red if the conditional branch goes."""
    guide = await make_drafted_guide(pages=3)

    first = await client.get(f"/g/{guide.public_slug}?step=2")
    again = await client.get(
        f"/g/{guide.public_slug}?step=2", headers={"If-None-Match": first.headers["etag"]}
    )
    other_step = await client.get(
        f"/g/{guide.public_slug}?step=3", headers={"If-None-Match": first.headers["etag"]}
    )

    assert again.status_code == 304
    assert other_step.status_code == 200, "a different step is a different body"


async def test_a_published_version_is_what_the_page_renders(
    client: AsyncClient, db: AsyncSession, make_drafted_guide: GuideFactory, blob_root: Path
) -> None:
    """D-023.5 on the HTML route too: a re-run must not change a printed code's page.

    Red if the page assembles from live rows when a version exists.
    """
    blobs = LocalBlobStore(blob_root)
    guide = await make_drafted_guide(instruction="Original", pages=2)
    async with db.begin():
        await publish_guide(db, guide.id, blobs)

    async with db.begin():
        steps = await StageOutputRepository(db).list_steps(guide.id)
        await StageOutputRepository(db).replace(
            guide.id,
            GuideStatus.SEGMENTED,
            StageOutput(
                rows=[
                    Step(
                        id=step.id,
                        guide_id=step.guide_id,
                        ordinal=step.ordinal,
                        instruction_text=f"Rewritten {step.ordinal}",
                        region_ids=list(step.region_ids),
                    )
                    for step in steps
                ]
            ),
        )

    body = (await client.get(f"/g/{guide.public_slug}")).text

    assert "Original 1" in body
    assert "Rewritten" not in body


# ----------------------------------------------------------------- local arrangements


def _now() -> datetime:
    return datetime.now(UTC)


async def _drafted(db: AsyncSession, blob_root: Path, *, source_filename: str) -> Guide:
    """`make_drafted_guide`, but with the filename stated. The fixture hardcodes one."""
    blobs = LocalBlobStore(blob_root)
    guide = Guide(
        source_filename=source_filename,
        source_blob_key="c" * 64,
        public_slug=generate_public_slug(),
    )
    outputs = StageOutputRepository(db)
    async with db.begin():
        await GuideRepository(db).create(guide)
        ref = await blobs.put(f"page of {guide.id}".encode(), PAGE_CONTENT_TYPE)
        page = Page(
            guide_id=guide.id, ordinal=1, width_px=100, height_px=100, image_blob_key=ref.key
        )
        await outputs.replace(guide.id, GuideStatus.RASTERIZED, StageOutput(rows=[page]))
        region = Region(page_id=page.id, kind=RegionKind.DIAGRAM, bbox=FULL_PAGE)
        await outputs.replace(guide.id, GuideStatus.LAID_OUT, StageOutput(rows=[region]))
        await outputs.replace(
            guide.id,
            GuideStatus.SEGMENTED,
            StageOutput(
                rows=[
                    Step(
                        guide_id=guide.id,
                        ordinal=1,
                        instruction_text=None,
                        region_ids=[region.id],
                    )
                ]
            ),
        )
        await GuideRepository(db).set_status(guide.id, GuideStatus.DRAFTED)
    return guide
