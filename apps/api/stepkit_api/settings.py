"""The HTTP edge's configuration: a connection string, a byte limit, and a wrapped core.

**This module wraps `stepkit_core.settings`; it does not replace it (D-024).** The core
module owns path anchoring, because the API, the worker and pytest do not share a working
directory and a CWD-relative `BLOB_STORE_PATH` means the API writes a page image where
the worker does not look, with nothing raised anywhere. That resolution belongs in the
package every process imports, so it is reached here through `core` rather than restated
-- a second `blob_store_path` field would be a second answer to a question that must have
exactly one.

**What belongs here instead is what only a service has.** `DATABASE_URL` is deliberately
absent from the core settings (D-024.5: a credential on an object every stage, adapter and
fixture can reach is how one ends up in a log line), so the one service that needs it reads
it itself. It is a `SecretStr`, which is not decoration: a settings object reaches a log
line, a `repr` in a traceback and a pydantic validation message sooner or later, and the
point is that none of those is a disclosure.

**`MAX_UPLOAD_BYTES` is the HTTP edge and is not the ingestor's bound.** `MAX_PDF_BYTES`
(64 MiB, `adapters/ingest/pdf.py`) backstops every path that is not an HTTP request --
a re-run of RASTERIZED, a future import tool, a fixture. The two numbers are different on
purpose: one is what this service will accept from an anonymous stranger over a socket,
the other is what a worker will spend memory on. Unifying them would quietly delete
whichever one was kept.

`pydantic-settings` is used here and not in `stepkit-core`, exactly as D-024.6 and the
P0-02a note leave it: the dependency is declared by `stepkit-api`, the lax coercion stays
away from money, and the values at this layer genuinely do come from the environment.
"""

from __future__ import annotations

from urllib.parse import urlsplit

import qrcode
from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from qrcode import constants as qr_constants

from stepkit_core.domain.slug import SLUG_LENGTH
from stepkit_core.settings import Settings as CoreSettings
from stepkit_core.settings import load_settings

__all__ = [
    "MAX_QR_VERSION",
    "MAX_UPLOAD_BYTES_DEFAULT",
    "MIN_MODULE_MM",
    "PLAYER_BASE_URL_DEFAULT",
    "PLAYER_PATH_TEMPLATE",
    "PRINTED_WIDTH_MM",
    "QR_ERROR_CORRECTION",
    "QUIET_ZONE_MODULES",
    "ApiSettings",
    "player_url",
]

# ---------------------------------------------------------------------------
# What a printed QR code resolves to, and what makes it printable (P0-14).
#
# These sit here rather than beside the route because the property they govern is a
# property of the *configuration*, not of a request: the symbol's version is decided by
# the length of the encoded URL, the slug's length is a constant, and the base URL is
# the one variable. A check inside the handler would refuse one guide at a time, in
# production, with an unscannable label already in somebody's hand. `routers/qr.py`
# imports them, which is why a reader of the route finds them named there too.
# ---------------------------------------------------------------------------

#: The path this service actually serves today.
#:
#: **Flipped to `/g/{slug}` on 2026-11-10, which is the path PLAN.md 2.4 and the P0-14 AC
#: always named.** It was `/player/{slug}` for exactly as long as nothing served the page
#: a scan is supposed to open: a code encoding a dead link is worse than an ugly one, and
#: `/player/{slug}` at least returned the guide as JSON.
#:
#: `routers/page.py` now serves `/g/{slug}` as a real rendered page, so the code and the
#: route agree again. `/player/{slug}` stays exactly as it was -- it is the JSON
#: representation, its tests pin it, and P0-13's HTML page is an addition beside it, not a
#: replacement for it.
#:
#: **The fallback alias below is deliberately NOT flipped with it.** `PUBLIC_BASE_URL` is
#: `http://localhost:3000`, an origin no phone on the LAN can reach and nothing currently
#: serves; `API_BASE_URL` points at the service that answers. That second literal moves
#: when a real public origin is configured, which is a deployment question and not this
#: one. One literal moved, one deliberately left -- see `docs/LESSONS.md` L-005 for why
#: reaching both ends outranks matching the plan's spelling.
PLAYER_PATH_TEMPLATE = "/g/{slug}"

#: Level M: about 15% of the symbol may be obscured and still decode. L is too little for
#: a label that gets printed, handled and taped to a part; Q and H buy robustness by
#: growing the symbol, which costs module pitch at a fixed 3 cm.
QR_ERROR_CORRECTION = qr_constants.ERROR_CORRECT_M

#: ISO/IEC 18004 requires four modules of light margin on every side. A symbol rendered
#: flush to the edge of the image will not decode against a dark surface, and nothing
#: about the payload or the error-correction level would say so.
QUIET_ZONE_MODULES = 4

#: The printed size AC3 names, in millimetres.
PRINTED_WIDTH_MM = 30.0

#: Below roughly half a millimetre a phone camera stops resolving the module grid at a
#: comfortable distance. This is the number that turns "scannable at 3 cm" from a hope
#: into arithmetic.
MIN_MODULE_MM = 0.5

#: The largest symbol that still clears `MIN_MODULE_MM` at `PRINTED_WIDTH_MM`. A
#: version-V symbol is `4V + 17` modules wide, plus the quiet zone on both sides.
#: Derived rather than written as a literal, so changing either bound moves it.
MAX_QR_VERSION = int((PRINTED_WIDTH_MM / MIN_MODULE_MM - 17 - 2 * QUIET_ZONE_MODULES) // 4)

#: Used when neither `PLAYER_BASE_URL` nor `API_BASE_URL` is set. The same value
#: `.env.example` documents for `API_BASE_URL`, so an unconfigured process and the
#: committed template describe the same service.
PLAYER_BASE_URL_DEFAULT = "http://localhost:8000"


def player_url(base_url: str, slug: str) -> str:
    """The address a QR code for `slug` encodes. One place builds it."""
    return base_url.rstrip("/") + PLAYER_PATH_TEMPLATE.format(slug=slug)


#: 25 MiB, the value `.env.example` documents for `MAX_UPLOAD_BYTES`. The literal is
#: repeated in neither place by accident: a default that disagreed with the committed
#: template would mean the template describes a service that does not exist.
MAX_UPLOAD_BYTES_DEFAULT = 26_214_400


class ApiSettings(BaseSettings):
    """Configuration for the HTTP service. Frozen: a setting is a decision, not a scratchpad.

    `extra="ignore"` because the process environment carries the worker's and the web
    app's keys too, and a service that refused to start because it could see
    `WORKER_POLL_INTERVAL_SECONDS` would be enforcing nothing useful.
    """

    model_config = SettingsConfigDict(frozen=True, extra="ignore", case_sensitive=False)

    #: `postgresql+asyncpg://...`. The only credential this service holds.
    database_url: SecretStr
    #: What this service will accept over a socket. See the module docstring for why it
    #: is not `MAX_PDF_BYTES`. Bounded below so a `0` or a negative value cannot disable
    #: the limit by looking like configuration.
    max_upload_bytes: int = Field(default=MAX_UPLOAD_BYTES_DEFAULT, gt=0)
    #: The anchored paths and the spend ceiling, loaded by the core module. A field
    #: rather than a call at every use site, so the configuration an app is running with
    #: is one object a test can state in full.
    core: CoreSettings = Field(default_factory=load_settings)

    #: The origin a printed QR code sends a phone to.
    #:
    #: **One setting, read from `PLAYER_BASE_URL` and falling back to `API_BASE_URL`.**
    #: `PUBLIC_BASE_URL` is `http://localhost:3000` -- the Next.js app, which P0-13
    #: creates and which does not exist yet -- so resolving against it today would print
    #: a dead link. The alias chain is where that is decided, and it is the whole of what
    #: P0-13 changes here: the fallback becomes `PUBLIC_BASE_URL`, and
    #: `PLAYER_PATH_TEMPLATE` becomes `/g/{slug}`.
    #:
    #: It must be the externally reachable origin. A phone cannot resolve `localhost`,
    #: and a code encoding it is valid, scannable and useless.
    player_base_url: str = Field(
        default=PLAYER_BASE_URL_DEFAULT,
        validation_alias=AliasChoices("player_base_url", "api_base_url"),
    )

    @field_validator("player_base_url")
    @classmethod
    def _must_resolve_and_print(cls, value: str) -> str:
        """Refuse a base URL that would make this deployment's codes unusable.

        Both failures are silent everywhere else. A scheme-less or `ftp://` base encodes
        a string no camera app will navigate to; a base long enough to push the symbol
        past `MAX_QR_VERSION` encodes a grid too fine to read at 3 cm. In neither case
        does anything raise -- the route returns 200, the PNG is well formed, and the
        person holding the label is the one who finds out.

        The length bound is measured by encoding the longest URL this deployment can ever
        produce -- every slug is exactly `SLUG_LENGTH` characters -- rather than by a
        character count standing in for one. The mapping from string length to symbol
        version is a table, and a hand-derived threshold would be a second copy of it.
        """
        base = value.strip().rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                "PLAYER_BASE_URL must be an absolute http:// or https:// origin: a QR "
                "code is resolved by a camera app, which navigates to nothing else. "
                f"Got {value!r}."
            )
        longest = player_url(base, "m" * SLUG_LENGTH)
        code = qrcode.QRCode(
            error_correction=QR_ERROR_CORRECTION, border=QUIET_ZONE_MODULES, box_size=1
        )
        code.add_data(longest)
        code.make(fit=True)
        if code.version > MAX_QR_VERSION:
            raise ValueError(
                f"PLAYER_BASE_URL is too long: {len(longest)} characters needs a version "
                f"{code.version} symbol, and anything past version {MAX_QR_VERSION} is "
                f"not scannable at {PRINTED_WIDTH_MM:.0f} mm -- its modules fall below "
                f"{MIN_MODULE_MM} mm. Use a shorter origin."
            )
        return base
