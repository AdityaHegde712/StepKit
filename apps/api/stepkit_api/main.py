"""The application: one factory, one lifespan, and a health check that actually checks.

**`create_app` takes its settings rather than reading them.** A module-level `app` built
from `os.environ` at import time cannot be pointed anywhere else, which makes every test
either a subprocess or a monkeypatch of the environment -- and makes the configuration an
app is running with invisible. The factory keeps `ApiSettings()` as the default, and a deployment
names the factory itself: `uvicorn --factory stepkit_api.main:create_app`. There is
deliberately no module-level `app` instance -- building one at import time would read
`DATABASE_URL` from the environment during `import stepkit_api.main`, so merely importing
the module would fail wherever that variable is absent, including in a test that only
wanted the settings class.

**`/healthz` executes a statement.** A health check that returns a constant is the single
most expensive bug this project could ship: P0-12 gates the worker's container on it, so
a 200 from a service that cannot reach Postgres converts a loud startup failure into a
pipeline that silently never runs, with every guide sitting at `RECEIVED` and no error
anywhere. It therefore opens a connection and runs `SELECT 1` -- and reports 503 when it
cannot, which is the only shape a container orchestrator acts on.

**The failure is logged and not published.** A driver error carries the DSN, the user and
the host. The response says `unreachable` and nothing else; the log line goes through
`summarise_failure`, whose redaction already strips anything with a URL scheme and every
absolute path (D-017.4), so the operator gets the exception type and a frame list and the
credential stays out of both.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

from fastapi import APIRouter, FastAPI, Request
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import HTMLResponse, JSONResponse, Response

from stepkit_api.access_log import install_slug_redaction
from stepkit_api.deps import MAX_CONCURRENT_PUBLIC_READS, AppResources, resources
from stepkit_api.routers import blobs, guides, page, player, qr
from stepkit_api.settings import ApiSettings
from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.pipeline.runner import summarise_failure
from stepkit_core.store.session import create_engine, create_session_factory

__all__ = ["BASELINE_SECURITY_HEADERS", "REDOC_VERSION", "SWAGGER_UI_VERSION", "create_app"]

#: Exact versions, for the reason `pymupdf>=2.0,<3` is pinned (D-021.6, D-022).
#:
#: FastAPI's own `/docs` loads `swagger-ui-dist@5` from jsdelivr and `/redoc` loads
#: `redoc@next`: a floating major and a floating *tag*, fetched by a browser against
#: this service's own origin, with no subresource integrity. Whatever the CDN resolves
#: those to on any given day runs with this origin's privileges, on the page an operator
#: opens to look at the service. Pinning is what turns "whatever is current" into a
#: version somebody chose and a change somebody has to make.
#:
#: Pinning rather than disabling the routes in production: these pages are how a reader
#: of this repository finds out what the service does, the exposure is an operator's
#: browser rather than the data, and an environment-conditional route is a behaviour
#: difference between what is tested and what is deployed -- which is the shape of the
#: `/healthz` bug this module's docstring is mostly about.
#:
#: What this does **not** fix: there is still no SRI, because `get_swagger_ui_html` has
#: no parameter for it and hand-writing the page would be more surface than the hazard.
#: A compromised build published under these exact versions would still execute. Phase 4
#: vendors both files behind `StaticFiles` if the player ever shares this origin.
SWAGGER_UI_VERSION: Final = "5.17.14"
REDOC_VERSION: Final = "2.1.5"
SWAGGER_JS_URL: Final = (
    f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{SWAGGER_UI_VERSION}/swagger-ui-bundle.js"
)
SWAGGER_CSS_URL: Final = (
    f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{SWAGGER_UI_VERSION}/swagger-ui.css"
)
REDOC_JS_URL: Final = (
    f"https://cdn.jsdelivr.net/npm/redoc@{REDOC_VERSION}/bundles/redoc.standalone.js"
)
DOCS_URL: Final = "/docs"
REDOC_URL: Final = "/redoc"

logger = logging.getLogger(__name__)

TITLE: Final = "StepKit API"
DESCRIPTION: Final = (
    "Uploads a flat-pack PDF assembly manual, reports what the pipeline has made of it, "
    "and serves the published guide a QR code resolves to."
)

#: Set on every response that does not set them itself.
#:
#: These shipped at `blobs.py` and at `page.py`'s 200 and were absent from `page.py`'s
#: 404 and from `qr.py`'s PNG -- neither exploitable, both explicit about their own
#: content type, and together they made the header a per-route decision whose next
#: instance was a coin flip. One middleware makes the *default* correct, which is the
#: only form in which "every response carries it" is a property rather than a habit.
#:
#: The per-route headers stay exactly where they are: they are more specific, the
#: middleware uses `setdefault`, and a route that has thought about its own framing or
#: referrer must win over a blanket value.
BASELINE_SECURITY_HEADERS: Final = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # `frame-ancestors 'none'` in the player's CSP says the same thing to a browser that
    # reads CSP; this is what says it to one that does not.
    "X-Frame-Options": "DENY",
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """`BASELINE_SECURITY_HEADERS` on every response, never overriding a route's own.

    Proven on `/healthz`, which sets none of them itself -- so deleting this class goes
    red somewhere no per-route header can mask the loss.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        for name, value in BASELINE_SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response


health_router = APIRouter(tags=["health"])


@health_router.get("/healthz", summary="Liveness, including database connectivity")
async def healthz(request: Request) -> JSONResponse:
    """200 when a statement reached Postgres, 503 when one could not.

    `engine.connect()` rather than the request session, because this must work when the
    pool is empty and must not depend on a dependency that itself needs the database.
    """
    # The health engine, not the request engine: the two have separate pools, so a
    # public read flood that occupies every request connection cannot make the liveness
    # probe slow. Before this, `/healthz` was measured going from 4.8 ms to 4.83 s under
    # 100 concurrent anonymous reads -- 48% of the compose healthcheck's 10 s timeout --
    # which is a health signal that fails because of the load it is supposed to report.
    engine = resources(request).health_engine
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except (SQLAlchemyError, OSError) as exc:
        logger.warning("healthz: database unreachable: %s", summarise_failure(exc))
        return JSONResponse({"status": "degraded", "database": "unreachable"}, status_code=503)
    return JSONResponse({"status": "ok", "database": "ok"})


def create_app(settings: ApiSettings | None = None) -> FastAPI:
    """Build the service. `settings` defaults to the process environment."""
    # `ApiSettings()` takes no arguments by design -- every value comes from the
    # environment -- but mypy reads pydantic's generated `__init__` and sees a missing
    # `database_url`. The alternative is pydantic's mypy plugin, which was tried and
    # rejected: it reports `Property "x0" is read-only` for every existing probe that
    # asserts a frozen model refuses a write, which would mean editing those tests.
    loaded = settings if settings is not None else ApiSettings()  # type: ignore[call-arg]

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        """Build the engine and the blob store once; dispose the pool on shutdown.

        `create_engine` opens no connection -- the pool is lazy -- so a database that is
        down at startup produces a 503 from `/healthz` rather than a container that will
        not boot and cannot say why.
        """
        url = loaded.database_url.get_secret_value()
        engine = create_engine(url)
        # A second engine, and therefore a second pool, for `/healthz` alone. One idle
        # connection is the whole cost; the alternative is a liveness probe that queues
        # behind request traffic and reports the service down because it is busy.
        health_engine = create_engine(url)
        application.state.resources = AppResources(
            settings=loaded,
            upload_slots=asyncio.Semaphore(guides.MAX_CONCURRENT_UPLOADS),
            public_read_slots=asyncio.Semaphore(MAX_CONCURRENT_PUBLIC_READS),
            engine=engine,
            health_engine=health_engine,
            session_factory=create_session_factory(engine),
            blobs=LocalBlobStore(loaded.core.blob_store_path),
        )
        try:
            yield
        finally:
            await engine.dispose()
            await health_engine.dispose()

    # Here and not in the Dockerfile CMD: uvicorn configures logging before it imports
    # this factory, so a filter attached now survives, and a deployment cannot lose the
    # redaction by starting the service some other way. `--no-access-log` was rejected --
    # see `access_log.py`.
    install_slug_redaction()

    application = FastAPI(
        title=TITLE,
        description=DESCRIPTION,
        version="0.1.0",
        lifespan=lifespan,
        # Both defaults are turned off and re-added below, because the constructor has
        # no way to say which script a doc page loads. See the version constants.
        docs_url=None,
        redoc_url=None,
    )

    @application.get(DOCS_URL, include_in_schema=False)
    async def swagger_ui() -> HTMLResponse:
        return get_swagger_ui_html(
            openapi_url=application.openapi_url or "/openapi.json",
            title=f"{TITLE} - Swagger UI",
            swagger_js_url=SWAGGER_JS_URL,
            swagger_css_url=SWAGGER_CSS_URL,
            # No OAuth flow exists here (D-001 ships no authentication), so the redirect
            # route FastAPI would otherwise mount is not mounted and not referenced.
            oauth2_redirect_url=None,
        )

    @application.get(REDOC_URL, include_in_schema=False)
    async def redoc() -> HTMLResponse:
        return get_redoc_html(
            openapi_url=application.openapi_url or "/openapi.json",
            title=f"{TITLE} - ReDoc",
            redoc_js_url=REDOC_JS_URL,
            with_google_fonts=False,
        )

    application.add_middleware(SecurityHeadersMiddleware)

    application.include_router(guides.router)
    application.include_router(player.router)
    # P0-13. `/g/{slug}` is the page a scan opens; `/blobs/{key}` is every picture on it.
    application.include_router(page.router)
    application.include_router(blobs.router)
    application.include_router(qr.router)
    application.include_router(health_router)
    return application
