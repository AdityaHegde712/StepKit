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

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from stepkit_core.settings import Settings as CoreSettings
from stepkit_core.settings import load_settings

__all__ = ["MAX_UPLOAD_BYTES_DEFAULT", "ApiSettings"]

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
