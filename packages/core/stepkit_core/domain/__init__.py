"""Domain models for StepKit.

This layer is deliberately dependency-free: it imports Pydantic and the standard
library, and nothing else. `tests/test_environment.py` fails the build if SQLAlchemy
or FastAPI ever leak in here, because the moment they do, every test that touches a
domain model starts needing a database.

The vocabulary, inner to outer:

    GuideStatus, RegionKind   closed enums shared by every layer
    BLOB_KEY_PATTERN          the shape of a stored blob key (D-011, D-015.4)
    PAGE_CONTENT_TYPE         the media type a `Page.image_blob_key` addresses
    BBox                      frozen value object, normalized page coordinates
    Guide                     aggregate root; mutable working state
    GuideVersion              immutable published snapshot a QR code resolves through
    GuideDocument             the frozen payload that snapshot carries (P0-09)
    DocumentStep, DocumentPart  the document's own, render-shaped sub-models
    Page, Region, Step, Part  stage outputs, each fully replaced on re-run (D-007)

Every model is identified by a UUID generated in the domain rather than by the
database, so a retried stage can write the same rows it wrote before.
"""

from __future__ import annotations

from .bbox import BBox
from .blob import BLOB_KEY_PATTERN
from .document import DocumentPart, DocumentStep, GuideDocument
from .enums import GuideStatus, RegionKind
from .guide import Guide, GuideVersion
from .page import PAGE_CONTENT_TYPE, Page
from .part import Part
from .region import Region
from .slug import PUBLIC_SLUG_PATTERN, generate_public_slug
from .step import NOT_YET_ENRICHED, Step

__all__ = [
    "BLOB_KEY_PATTERN",
    "NOT_YET_ENRICHED",
    "PAGE_CONTENT_TYPE",
    "PUBLIC_SLUG_PATTERN",
    "BBox",
    "DocumentPart",
    "DocumentStep",
    "Guide",
    "GuideDocument",
    "GuideStatus",
    "GuideVersion",
    "Page",
    "Part",
    "Region",
    "RegionKind",
    "Step",
    "generate_public_slug",
]
