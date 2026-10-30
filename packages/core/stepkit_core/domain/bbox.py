"""Normalized page-coordinate rectangle."""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import ConfigDict, Field, model_validator

from ._base import DomainModel

# Coordinates are fractions of the page, not pixels, so a crop computed at 200 DPI
# stays correct if the page is re-rasterized at 400 DPI (D-007 lets any stage re-run).
NormalizedCoord = Annotated[float, Field(ge=0.0, le=1.0)]


class BBox(DomainModel):
    """Axis-aligned box in normalized `[0, 1]` page coordinates, origin top-left.

    Stored as two corners rather than origin-plus-size: with `x, y, w, h` a box that
    runs off the page is representable with every field individually in range, so the
    out-of-bounds check becomes an arithmetic one that is easy to forget. With two
    corners, "inside the page" is a per-field constraint and only the ordering needs
    a model validator.

    **The caller owns clamping.** The bound is exact, so a layout adapter computing
    `x1 = x_px / width_px` can produce `1.0000000000000002` from arithmetic that is
    conceptually exactly 1.0, and this model will reject it. That is deliberate -- a
    tolerance here would hide a genuinely out-of-page region just as readily -- so an
    adapter converting pixels to fractions must clamp to `[0.0, 1.0]` before
    constructing a BBox. Applies to P0-08 and to every Phase 1 layout analyzer.
    """

    # Frozen so a BBox can key a crop cache: the same region re-derived by a re-run
    # stage must hash to the same entry (D-011 content addressing).
    model_config = ConfigDict(frozen=True)

    x0: NormalizedCoord
    y0: NormalizedCoord
    x1: NormalizedCoord
    y1: NormalizedCoord

    @model_validator(mode="after")
    def _corners_must_be_ordered(self) -> Self:
        if self.x1 <= self.x0 or self.y1 <= self.y0:
            raise ValueError(
                f"BBox requires x1 > x0 and y1 > y0; got "
                f"({self.x0}, {self.y0}) -> ({self.x1}, {self.y1})"
            )
        return self

    @property
    def width(self) -> float:
        """Fraction of page width. Multiplied by page pixel width to crop at any DPI."""
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        """Fraction of page height. Multiplied by page pixel height to crop at any DPI."""
        return self.y1 - self.y0
