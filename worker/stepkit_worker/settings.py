"""The worker's configuration: a connection string, a poll interval, and a wrapped core.

Shaped exactly like `stepkit_api.settings` and for the same reasons (D-024, D-025.5).
`stepkit_core.settings` owns path anchoring, so `BLOB_STORE_PATH` resolves against the
repository root rather than against whatever directory this process started in -- which
is the whole point for a worker, because the API and the worker do **not** share a
working directory once P0-12 puts the worker in a container. It is reached through
`core`; a second `blob_store_path` field here would be a second answer to a question that
must have exactly one.

**`DATABASE_URL` is a `SecretStr` and is the only credential.** A settings object reaches
a log line and a traceback `repr` sooner or later, and this process writes structured
logs by design.

**What is deliberately *not* a setting.** `.env.example` documents
`WORKER_MAX_ATTEMPTS` and `WORKER_VISIBILITY_TIMEOUT_SECONDS`; both are module constants
in `stepkit_core.store.queue` (`MAX_ATTEMPTS`, `VISIBILITY_TIMEOUT`) and P0-05 decided
they stay constants because no caller needs to vary them (D-008). Reading them here would
create a knob that changes nothing, which is worse than the documentation gap; the
template is annotated instead.
"""

from __future__ import annotations

import os
import socket

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from stepkit_core.settings import Settings as CoreSettings
from stepkit_core.settings import load_settings

__all__ = ["POLL_INTERVAL_SECONDS_DEFAULT", "WorkerSettings", "default_worker_id"]

#: D-006: "a 1s poll interval is invisible for multi-second pipeline stages". The same
#: value `.env.example` documents for `WORKER_POLL_INTERVAL_SECONDS`; a default that
#: disagreed with the committed template would mean the template is fiction.
POLL_INTERVAL_SECONDS_DEFAULT = 1.0


def default_worker_id() -> str:
    """Host and pid, which is what identifies one worker *process* in a log or a job row.

    `jobs.claimed_by` is `VARCHAR(128)` and is the forensic trace a crashed claim leaves,
    so it has to name a process and not a deployment: two replicas sharing an id make
    "which worker was holding this job" unanswerable, and the fence in
    `store/queue.py:_owned_by` leans on `claimed_at` precisely because `claimed_by` alone
    is reused across restarts.
    """
    return f"{socket.gethostname()}-{os.getpid()}"[:128]


class WorkerSettings(BaseSettings):
    """Configuration for the pipeline worker. Frozen: a setting is a decision.

    `extra="ignore"` because the process environment carries the API's and the web app's
    keys too, and a worker that refused to start because it could see `MAX_UPLOAD_BYTES`
    would be enforcing nothing useful.
    """

    model_config = SettingsConfigDict(frozen=True, extra="ignore", case_sensitive=False)

    #: `postgresql+asyncpg://...`. The only credential this process holds.
    database_url: SecretStr
    #: Seconds between polls of an empty queue. Bounded below, so a `0` cannot turn the
    #: loop into a busy spin that looks like configuration.
    worker_poll_interval_seconds: float = Field(default=POLL_INTERVAL_SECONDS_DEFAULT, gt=0)
    #: Overridable so a container can name itself; defaults to host and pid.
    worker_id: str = Field(default_factory=default_worker_id, min_length=1, max_length=128)
    log_level: str = "INFO"
    #: The anchored paths and the spend ceiling, loaded by the core module.
    core: CoreSettings = Field(default_factory=load_settings)
