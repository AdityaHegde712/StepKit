"""Behavioural contract for the domain layer (task P0-02).

Every later task imports these models, so the assertions here are the cheapest
place in the project to catch a wrong shape. They are deliberately written
against the public vocabulary re-exported from `stepkit_core.domain`, not against
module paths, so the file layout can change without rewriting the contract.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from stepkit_core.domain import (
    BLOB_KEY_PATTERN,
    NOT_YET_ENRICHED,
    BBox,
    DocumentPart,
    DocumentStep,
    Guide,
    GuideDocument,
    GuideStatus,
    GuideVersion,
    Page,
    Part,
    Region,
    RegionKind,
    Step,
)

# ---------------------------------------------------------------------------
# Sample instances. One per model, used by the contract tests that must hold for
# every model (round-trip, extra-field rejection). A model added to the domain
# without an entry here is caught by test_every_domain_model_is_covered.
# ---------------------------------------------------------------------------

GUIDE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
PAGE_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
REGION_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
FIXED_TIME = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
# Blob keys are lowercase SHA-256 digests (D-015.4); "sha256:a" no longer validates.
SOURCE_BLOB_KEY = "1" * 64
PAGE_BLOB_KEY = "2" * 64


SAMPLE_DOCUMENT = GuideDocument(
    guide_id=GUIDE_ID,
    public_slug="k7xq2m9p",
    source_filename="billy.pdf",
    created_at=FIXED_TIME,
    steps=(DocumentStep(ordinal=1, instruction=None, image_urls=("/blobs/" + "a" * 64,)),),
    parts=(DocumentPart(name="15mm cam lock", quantity=8, identifier="100347"),),
)


def sample_models() -> dict[str, BaseModel]:
    return {
        "BBox": BBox(x0=0.1, y0=0.2, x1=0.8, y1=0.9),
        "Guide": Guide(
            id=GUIDE_ID,
            source_filename="billy.pdf",
            source_blob_key=SOURCE_BLOB_KEY,
            public_slug="k7xq2m9p",
            created_at=FIXED_TIME,
            updated_at=FIXED_TIME,
        ),
        "DocumentPart": DocumentPart(name="15mm cam lock", quantity=8, identifier="100347"),
        "DocumentStep": DocumentStep(
            ordinal=1, instruction=None, image_urls=("/blobs/" + "a" * 64,)
        ),
        "GuideDocument": SAMPLE_DOCUMENT,
        "GuideVersion": GuideVersion(
            guide_id=GUIDE_ID,
            version_number=1,
            published_at=FIXED_TIME,
            document=SAMPLE_DOCUMENT,
        ),
        "Page": Page(
            id=PAGE_ID,
            guide_id=GUIDE_ID,
            ordinal=1,
            width_px=1654,
            height_px=2339,
            image_blob_key=PAGE_BLOB_KEY,
        ),
        "Region": Region(
            id=REGION_ID,
            page_id=PAGE_ID,
            kind=RegionKind.DIAGRAM,
            bbox=BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0),
        ),
        "Step": Step(guide_id=GUIDE_ID, ordinal=1, region_ids=[REGION_ID]),
        "Part": Part(guide_id=GUIDE_ID, name="15mm cam lock", quantity=8, identifier="100347"),
    }


ALL_SAMPLES = sorted(sample_models().items())


# ---------------------------------------------------------------------------
# AC1 / AC6 — the models exist, forbid extras, and the layer stays dependency-free
# ---------------------------------------------------------------------------


def test_every_domain_model_is_covered_by_the_contract_tests() -> None:
    """A new model must be added to `sample_models`, or the contract silently skips it.

    Without this, adding a model and forgetting the sample means round-trip and
    extra-field coverage pass vacuously -- the same silent-green failure as B-002.
    """
    import stepkit_core.domain as domain

    exported_models = {
        name
        for name in domain.__all__
        if isinstance(getattr(domain, name), type) and issubclass(getattr(domain, name), BaseModel)
    }
    assert exported_models == set(sample_models())


@pytest.mark.parametrize(("name", "instance"), ALL_SAMPLES)
def test_model_forbids_extra_fields(name: str, instance: BaseModel) -> None:
    payload: dict[str, Any] = instance.model_dump(mode="json")
    payload["smuggled_field"] = "nope"
    with pytest.raises(ValidationError, match="smuggled_field"):
        type(instance).model_validate(payload)


@pytest.mark.parametrize(("name", "instance"), ALL_SAMPLES)
def test_model_round_trips_through_json(name: str, instance: BaseModel) -> None:
    """AC5: `model_dump_json()` -> `model_validate_json()` is an identity."""
    restored = type(instance).model_validate_json(instance.model_dump_json())
    assert restored == instance


# ---------------------------------------------------------------------------
# AC2 / GuideStatus — enum membership is pinned to PLAN.md 2.1
# ---------------------------------------------------------------------------


def test_guide_status_members_match_plan_section_2_1() -> None:
    assert [status.value for status in GuideStatus] == [
        "RECEIVED",
        "RASTERIZED",
        "LAID_OUT",
        "SEGMENTED",
        "ENRICHED",
        "DRAFTED",
        "PUBLISHED",
        "FAILED",
    ]


def test_region_kind_members_match_acceptance_criteria() -> None:
    assert [kind.value for kind in RegionKind] == [
        "diagram",
        "text",
        "part_table",
        "step_number",
        "callout",
        "unknown",
    ]


def test_enums_serialize_as_their_string_values() -> None:
    """A status column and a JSON payload must agree, so the value is the wire format."""
    guide = sample_models()["Guide"]
    assert isinstance(guide, Guide)
    assert '"status":"RECEIVED"' in guide.model_dump_json()


# ---------------------------------------------------------------------------
# AC4 — BBox is a validated, normalized, frozen value object
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("x0", "y0", "x1", "y1"),
    [
        (-0.01, 0.0, 1.0, 1.0),
        (0.0, -0.01, 1.0, 1.0),
        (0.0, 0.0, 1.01, 1.0),
        (0.0, 0.0, 1.0, 1.01),
    ],
)
def test_bbox_rejects_coordinates_outside_the_unit_square(
    x0: float, y0: float, x1: float, y1: float
) -> None:
    with pytest.raises(ValidationError, match=r"less_than_equal|greater_than_equal"):
        BBox(x0=x0, y0=y0, x1=x1, y1=y1)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_bbox_rejects_non_finite_coordinates(bad: float) -> None:
    """Pinned explicitly: today these are rejected only as a side effect of `ge`/`le`.

    Pydantic's `allow_inf_nan` defaults to True, so relaxing either bound later would
    let NaN through, and a NaN crop silently becomes an empty image rather than an error.
    """
    with pytest.raises(ValidationError):
        BBox(x0=0.0, y0=0.0, x1=bad, y1=1.0)


@pytest.mark.parametrize(
    ("x0", "y0", "x1", "y1"),
    [
        (0.8, 0.0, 0.2, 1.0),  # x inverted
        (0.0, 0.8, 1.0, 0.2),  # y inverted
        (0.5, 0.0, 0.5, 1.0),  # zero width
        (0.0, 0.5, 1.0, 0.5),  # zero height
    ],
)
def test_bbox_rejects_inverted_or_degenerate_boxes(
    x0: float, y0: float, x1: float, y1: float
) -> None:
    with pytest.raises(ValidationError, match="x1 > x0 and y1 > y0"):
        BBox(x0=x0, y0=y0, x1=x1, y1=y1)


def test_bbox_bounds_are_inclusive_so_a_full_page_region_is_representable() -> None:
    """0.0 and 1.0 must both be legal: P0-08 emits exactly this box for every page."""
    assert BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0).model_dump() == {
        "x0": 0.0,
        "y0": 0.0,
        "x1": 1.0,
        "y1": 1.0,
    }


def test_bbox_is_frozen_and_hashable() -> None:
    """Crops are deduplicated and cached by value, so BBox must be usable as a key."""
    box = BBox(x0=0.1, y0=0.1, x1=0.5, y1=0.5)
    with pytest.raises(ValidationError):
        box.x0 = 0.2
    assert len({box, BBox(x0=0.1, y0=0.1, x1=0.5, y1=0.5)}) == 1


def test_bbox_dimensions_are_fractions_of_the_page() -> None:
    """Expected values derived by hand, not by calling the production helper."""
    box = BBox(x0=0.25, y0=0.10, x1=0.75, y1=0.60)
    assert box.width == pytest.approx(0.50)
    assert box.height == pytest.approx(0.50)


# ---------------------------------------------------------------------------
# AC3 — ordinals are 1-based positive integers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ordinal", [0, -1])
def test_step_ordinal_rejects_zero_and_negatives(ordinal: int) -> None:
    with pytest.raises(ValidationError):
        Step(guide_id=GUIDE_ID, ordinal=ordinal)


def test_step_ordinal_accepts_one() -> None:
    assert Step(guide_id=GUIDE_ID, ordinal=1).ordinal == 1


@pytest.mark.parametrize("ordinal", [0, -1])
def test_page_ordinal_rejects_zero_and_negatives(ordinal: int) -> None:
    with pytest.raises(ValidationError):
        Page(
            guide_id=GUIDE_ID,
            ordinal=ordinal,
            width_px=10,
            height_px=10,
            image_blob_key=SOURCE_BLOB_KEY,
        )


@pytest.mark.parametrize("dimension", ["width_px", "height_px"])
def test_page_pixel_dimensions_must_be_positive(dimension: str) -> None:
    kwargs: dict[str, Any] = {
        "guide_id": GUIDE_ID,
        "ordinal": 1,
        "width_px": 10,
        "height_px": 10,
        "image_blob_key": SOURCE_BLOB_KEY,
        dimension: 0,
    }
    with pytest.raises(ValidationError):
        Page(**kwargs)


@pytest.mark.parametrize("quantity", [0, -3])
def test_part_quantity_must_be_positive(quantity: int) -> None:
    with pytest.raises(ValidationError):
        Part(guide_id=GUIDE_ID, name="cam lock", quantity=quantity)


# ---------------------------------------------------------------------------
# Step.instruction_text — "not enriched" must be distinguishable from "empty"
# ---------------------------------------------------------------------------


def test_unenriched_step_has_no_instruction_text() -> None:
    assert Step(guide_id=GUIDE_ID, ordinal=1).instruction_text is None


def test_enriched_empty_string_is_distinct_from_unenriched() -> None:
    """The VLM returning "" is a quality bug; it must not read as "not yet run"."""
    enriched_to_empty = Step(guide_id=GUIDE_ID, ordinal=1, instruction_text="")
    unenriched = Step(guide_id=GUIDE_ID, ordinal=1)
    assert enriched_to_empty.is_enriched is True
    assert unenriched.is_enriched is False
    assert enriched_to_empty.instruction_text != unenriched.instruction_text


def test_display_instruction_uses_the_single_placeholder_constant() -> None:
    """P0-08 requires the literal placeholder; it lives here once, not at each call site."""
    assert NOT_YET_ENRICHED == "[not yet enriched]"
    assert Step(guide_id=GUIDE_ID, ordinal=1).display_instruction == NOT_YET_ENRICHED
    enriched = Step(guide_id=GUIDE_ID, ordinal=1, instruction_text="Insert dowel.")
    assert enriched.display_instruction == "Insert dowel."


# ---------------------------------------------------------------------------
# Identity, timestamps, and the Guide / GuideVersion mutability split
# ---------------------------------------------------------------------------


def test_ids_are_generated_in_the_domain_not_by_the_database() -> None:
    """Client-generated ids make a retried stage idempotent without a round trip (D-007)."""
    first = Step(guide_id=GUIDE_ID, ordinal=1)
    second = Step(guide_id=GUIDE_ID, ordinal=1)
    assert isinstance(first.id, uuid.UUID)
    assert first.id != second.id


def test_guide_timestamps_are_timezone_aware() -> None:
    guide = Guide(source_filename="a.pdf", source_blob_key=SOURCE_BLOB_KEY, public_slug="abc12345")
    assert guide.created_at.tzinfo is not None
    assert guide.created_at.utcoffset() is not None


def test_naive_timestamps_are_rejected() -> None:
    """A naive datetime from a DB driver would silently compare wrong against UTC."""
    with pytest.raises(ValidationError):
        Guide(
            source_filename="a.pdf",
            source_blob_key=SOURCE_BLOB_KEY,
            public_slug="abc12345",
            created_at=datetime(2026, 10, 30, 12, 0),  # noqa: DTZ001
        )


def test_guide_is_mutable_working_state() -> None:
    guide = Guide(source_filename="a.pdf", source_blob_key=SOURCE_BLOB_KEY, public_slug="abc12345")
    guide.status = GuideStatus.RASTERIZED
    assert guide.status is GuideStatus.RASTERIZED


def test_guide_rejects_an_illegal_status_assigned_after_construction() -> None:
    """`validate_assignment=True` is load-bearing: a Guide is driven through a state machine.

    Without this assertion the flag could be deleted and every other test would still
    pass -- declarative config whose failure nobody has observed, which is B-004 exactly.
    """
    guide = Guide(source_filename="a.pdf", source_blob_key=SOURCE_BLOB_KEY, public_slug="abc12345")
    with pytest.raises(ValidationError):
        guide.status = "GARBAGE"  # type: ignore[assignment]


def test_guide_rejects_an_unknown_attribute_assigned_after_construction() -> None:
    """`extra="forbid"` must hold post-construction too, not only at parse time."""
    guide = Guide(source_filename="a.pdf", source_blob_key=SOURCE_BLOB_KEY, public_slug="abc12345")
    with pytest.raises(ValidationError):
        guide.smuggled = 1  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "slug", ["../../etc/passwd", "has space", "UPPER123", "short7", "a" * 33, "sl/ash12"]
)
def test_public_slug_rejects_values_unsafe_in_a_public_route(slug: str) -> None:
    """The slug is interpolated into `/g/{slug}` and burned into a printed QR code.

    Constrained here rather than at each consumer, because P0-10, P0-13 and P0-14 all
    handle it and a charset check repeated three times is a charset check enforced twice.
    """
    with pytest.raises(ValidationError):
        Guide(source_filename="a.pdf", source_blob_key=SOURCE_BLOB_KEY, public_slug=slug)


@pytest.mark.parametrize("filename", ["../evil.pdf", "dir/a.pdf", "a\\b.pdf", "   ", ""])
def test_source_filename_rejects_path_separators_and_blanks(filename: str) -> None:
    """Arrives verbatim from an uploaded multipart part; it is a label, never a path."""
    with pytest.raises(ValidationError):
        Guide(source_filename=filename, source_blob_key=SOURCE_BLOB_KEY, public_slug="abc12345")


@pytest.mark.parametrize(
    "bad_key",
    ["", "sha256:abc", "../../etc/passwd", "pages/3.png", "A" * 64, "0" * 63, "z" * 64],
)
def test_source_blob_key_must_be_a_content_address(bad_key: str) -> None:
    """D-011/D-015.4. The durable copy of the key carries the constraint too.

    `BlobRef` validating the key is not enough: the ref is ephemeral and this field
    is what persists and what `LocalBlobStore` joins to a filesystem path in P0-07.
    A key that reaches the row unvalidated is a path-traversal surface.
    """
    with pytest.raises(ValidationError):
        Guide(source_filename="a.pdf", source_blob_key=bad_key, public_slug="abc12345")


@pytest.mark.parametrize(
    "bad_key", ["", "sha256:abc", "../../etc/passwd", "A" * 64, "0" * 63, "z" * 64]
)
def test_image_blob_key_must_be_a_content_address(bad_key: str) -> None:
    with pytest.raises(ValidationError):
        Page(guide_id=GUIDE_ID, ordinal=1, width_px=10, height_px=10, image_blob_key=bad_key)


def test_blob_key_pattern_is_shared_rather_than_re_spelled() -> None:
    """One pattern, three fields. Two copies drift and only one of them is tested."""
    for model, field in ((Guide, "source_blob_key"), (Page, "image_blob_key")):
        metadata = model.model_fields[field].metadata
        patterns = [getattr(m, "pattern", None) for m in metadata]
        assert BLOB_KEY_PATTERN in patterns, f"{model.__name__}.{field} does not use the constant"


def test_last_error_is_length_bounded() -> None:
    """A stringified traceback round-trips into an API response; unbounded is a DoS shape."""
    with pytest.raises(ValidationError):
        Guide(
            source_filename="a.pdf",
            source_blob_key=SOURCE_BLOB_KEY,
            public_slug="abc12345",
            last_error="x" * 2001,
        )


def test_non_utc_offsets_survive_json_round_trip_byte_for_byte() -> None:
    """Model equality cannot see this, which is why it is asserted on the JSON.

    `datetime` compares instants, so a Guide at +05:30 and the same instant at +00:00
    are `==`. The round-trip test is therefore blind to a future change that normalises
    timestamps to UTC on dump, even though that silently rewrites stored data.
    """
    offset = timezone(timedelta(hours=5, minutes=30))
    guide = Guide(
        source_filename="a.pdf",
        source_blob_key=SOURCE_BLOB_KEY,
        public_slug="abc12345",
        created_at=datetime(2026, 10, 30, 12, 0, tzinfo=offset),
        updated_at=datetime(2026, 10, 30, 12, 0, tzinfo=offset),
    )
    restored = Guide.model_validate_json(guide.model_dump_json())
    assert restored.model_dump_json() == guide.model_dump_json()
    assert "+05:30" in guide.model_dump_json()


def test_guide_starts_in_received() -> None:
    guide = Guide(source_filename="a.pdf", source_blob_key=SOURCE_BLOB_KEY, public_slug="abc12345")
    assert guide.status is GuideStatus.RECEIVED


def test_guide_version_is_immutable() -> None:
    """An already-printed QR resolves through a version; it may never be edited in place."""
    version = GuideVersion(guide_id=GUIDE_ID, version_number=1, document=SAMPLE_DOCUMENT)
    with pytest.raises(ValidationError):
        version.version_number = 2


@pytest.mark.parametrize("version_number", [0, -1])
def test_guide_version_number_must_be_positive(version_number: int) -> None:
    with pytest.raises(ValidationError):
        GuideVersion(guide_id=GUIDE_ID, version_number=version_number, document=SAMPLE_DOCUMENT)
