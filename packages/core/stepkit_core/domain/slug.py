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

import secrets

PUBLIC_SLUG_PATTERN = r"^[a-z0-9]{8,32}$"


__all__ = ["PUBLIC_SLUG_PATTERN", "SLUG_ALPHABET", "SLUG_LENGTH", "generate_public_slug"]

#: Exactly the charset `PUBLIC_SLUG_PATTERN` admits, so a generated slug cannot fail the
#: validator that every consumer of this value relies on.
SLUG_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"

#: 16 characters over a 36-symbol alphabet is log2(36) * 16 = 82.7 bits, comfortably past
#: the 64 the QR task requires (P0-14 AC2) and short enough to read off a printed label.
SLUG_LENGTH = 16


def generate_public_slug() -> str:
    """A fresh public slug. Unguessable, and unrelated to the guide's id.

    `secrets`, never `random`: this string is the only thing standing between an
    anonymous reader and a guide, because D-001 puts no authentication in front of
    `/g/{slug}`. A slug derived from the guide id -- or drawn from a seeded PRNG -- makes
    the whole corpus enumerable from one published guide.

    **It lives here rather than in P0-14 because P0-10 needs one first.** `Guide.public_slug`
    is required (D-014.3) and the upload endpoint is the first caller that has to mint
    one; TASKS P0-14 note 2a names this move and leaves the QR rendering behind.
    """
    return "".join(secrets.choice(SLUG_ALPHABET) for _ in range(SLUG_LENGTH))
