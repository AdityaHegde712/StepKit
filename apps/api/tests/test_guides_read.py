"""`GET /guides/{id}`: what a reviewer is told about a guide in flight (AC3).

Three claims, and one of them is about what is *not* there. `last_error` reaches this
response unauthenticated (D-001 puts no login in front of it), so the endpoint publishes
the **headline** of the stored summary and nothing below it (D-026): the exception's class
and an opaque `error_id` for an internal fault, or the author's own sentence for a
user-facing one. Not a second redaction pass -- the projection is exact, and a second
denylist is the mistake L-003 records -- and not a wider payload with the source blob key
in it. The frames and the chained message stay in the column, where an operator reads
them over the database.

**"Current stage" is the stage the guide is being driven into**, read off
`STAGE_SUCCESSOR` rather than stored. A guide at `RASTERIZED` has finished rasterizing
and the next thing that happens to it is layout, which is what a progress display wants
to say. `DRAFTED` has no successor and `FAILED` has no memory of where it was (D-017.1:
`set_status` overwrites the pre-failure status), so both report `null` -- stated here so
the `null` is a decision a reader can check rather than a gap.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient

from stepkit_core.domain import Guide, GuideStatus
from stepkit_core.pipeline.runner import publishable_summary, summarise_failure
from stepkit_core.pipeline.stages import FIRST_STAGE, STAGE_SUCCESSOR

pytestmark = pytest.mark.integration

GuideFactory = Callable[..., Awaitable[Guide]]

RESPONSE_FIELDS = {"guide_id", "status", "stage", "last_error"}


@pytest.mark.parametrize("status", list(GuideStatus))
async def test_the_status_endpoint_reports_the_status_and_the_stage_it_is_driving_toward(
    client: AsyncClient, make_guide: GuideFactory, status: GuideStatus
) -> None:
    """Enumerated over every `GuideStatus`, so a new one cannot land without a decision.

    Fails if `stage` is hard-coded, or derived from anything other than `STAGE_SUCCESSOR`
    -- the two mappings would then be two sources of truth for the pipeline's order and
    would drift the first time a stage is inserted (D-015.3's objection).
    """
    guide = await make_guide(status=status)

    response = await client.get(f"/guides/{guide.id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == status.value
    expected = FIRST_STAGE if status is GuideStatus.RECEIVED else STAGE_SUCCESSOR.get(status)
    assert body["stage"] == (None if expected is None else expected.value)


async def test_a_failed_guide_reports_the_publishable_half_of_the_stored_summary(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """The endpoint projects; it does not re-sanitise, and it does not widen (SEC1/SEC2).

    The fixture is a real `summarise_failure` output, so it carries the frame list the
    column is meant to carry -- and the response carries the headline of that summary and
    nothing below it. Fails if a second redaction pass is added here (the projection
    would no longer be exact), if the field is dropped for a non-failed status check this
    guide does not satisfy, and if the whole stored string is published again.

    **This assertion was changed by the P0-10 security remediation.** It previously read
    `response.json()["last_error"] == summary`, which is the defect SEC1 and SEC2 name:
    `summary` carries the exception's own message and eight traceback frames, and this
    route is unauthenticated. The claim it was protecting -- "no second pass here" -- is
    kept, stated against the projection instead of against the whole column.
    """
    try:
        raise ValueError("the segmenter found no steps")
    except ValueError as exc:
        summary = summarise_failure(exc)
    guide = await make_guide(status=GuideStatus.FAILED, last_error=summary)

    response = await client.get(f"/guides/{guide.id}")

    assert response.status_code == 200, response.text
    published = response.json()["last_error"]
    assert published == publishable_summary(summary)
    assert published is not None and "  at " not in published, published
    assert "the segmenter found no steps" not in published, published


async def test_a_failed_guide_publishes_no_host_no_port_no_sql_and_no_parameters(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """SEC1, end to end over HTTP: the leak the denylist could not see (B-016).

    A chained driver failure's `str()` carries the database host, its port, the statement
    and the bound row values; none of them is a URL and none is an absolute path, so
    `_redact` leaves all four intact and `GET /guides/{id}` hands them to an anonymous
    caller. Red the moment the response carries the stored summary again.
    """

    class LookalikeOperationalError(RuntimeError):
        """`str()` shaped as SQLAlchemy's `StatementError.__str__` builds it."""

    try:
        raise LookalikeOperationalError(
            "(ConnectionRefusedError) [Errno 111] Connect call failed ('10.1.2.3', 5432)\n"
            "[SQL: INSERT INTO guides (id, source_filename) VALUES ($1, $2)]\n"
            "[parameters: {'source_filename': 'another-uploaders-secret-manual.pdf'}]"
        )
    except LookalikeOperationalError as exc:
        summary = summarise_failure(exc)
    guide = await make_guide(status=GuideStatus.FAILED, last_error=summary)

    body = (await client.get(f"/guides/{guide.id}")).text

    for needle in (
        "10.1.2.3",
        "5432",
        "INSERT INTO",
        "another-uploaders-secret-manual",
        "guides.py",
        "  at ",
    ):
        assert needle not in body, f"{needle!r} reached an anonymous client: {body}"
    assert "LookalikeOperationalError" in body, body
    assert "error_id=" in body, body


async def test_a_healthy_guide_reports_no_error(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """Fails if `last_error` is invented for guides that have not failed."""
    guide = await make_guide(status=GuideStatus.SEGMENTED)

    assert (await client.get(f"/guides/{guide.id}")).json()["last_error"] is None


async def test_the_status_response_carries_nothing_beyond_the_four_documented_fields(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """D-001 means this response is public; the guide row is not.

    Fails the moment the handler starts returning the `Guide` model itself, which would
    publish `source_blob_key` -- the content address of the uploaded manual, which
    `LocalBlobStore` serves at `/blobs/<key>` -- to anyone holding a guide id.
    """
    guide = await make_guide(status=GuideStatus.ENRICHED)

    body = await (await client.get(f"/guides/{guide.id}")).aread()
    payload = (await client.get(f"/guides/{guide.id}")).json()

    assert set(payload) == RESPONSE_FIELDS, payload
    assert guide.source_blob_key.encode() not in body


async def test_an_unknown_guide_id_is_a_404(client: AsyncClient) -> None:
    """Fails if a missing row is reported as a 200 with empty fields, or as a 500."""
    response = await client.get(f"/guides/{uuid.uuid4()}")

    assert response.status_code == 404, response.text


async def test_a_guide_id_that_is_not_a_uuid_is_refused_without_touching_the_database(
    client: AsyncClient,
) -> None:
    """Fails if the path parameter is typed `str` and interpolated into a query.

    422 rather than 404 is FastAPI's own answer for a malformed path parameter, and the
    point of asserting it is that the value never becomes a query at all.
    """
    response = await client.get("/guides/not-a-uuid")

    assert response.status_code == 422, response.text
