"""The shape of a guide's public slug, shared by every field that stores one.

A leaf module for the same reason `blob.py` is one: the slug is constrained on `Guide`,
restated as a CHECK in `store/models.py`, and carried on the published `GuideDocument`
(P0-09), and `guide.py` imports `document.py` -- so a pattern defined on `Guide` could
not be reached from the document without an import cycle. It is a `str` constant with no
dependency, so sharing it costs the domain nothing.

Lowercase alphanumerics only. Not an entropy policy -- P0-14 owns how many bits the slug
carries -- but a charset contract, because this string is interpolated into the public
route `/g/{slug}` and burned into a printed QR code. `../..`, whitespace and case
variants are all excluded here so no consumer has to remember to exclude them.
"""

from __future__ import annotations

PUBLIC_SLUG_PATTERN = r"^[a-z0-9]{8,32}$"
