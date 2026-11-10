"""Configuration, liveness and the published contract (AC5, AC6).

**`/healthz` is this project's defining bug waiting to happen.** A health check that
returns 200 because it never touched anything is worse than no health check: compose
(P0-12) gates the worker on it, and a service reporting healthy against a database it
cannot reach turns a loud startup failure into a pipeline that silently never runs. So
the probe below points the app at a port with nothing behind it and requires a 503 --
the only shape of test that can tell a real check from a constant.

**Settings wrap the core module rather than replacing it (D-024).** `stepkit_core.settings`
owns path anchoring, because the API, the worker and pytest do not share a working
directory; `pydantic-settings` belongs at the HTTP edge, where the values are a
connection string and a byte limit. Asserted both ways: the wrapper exposes the anchored
path, and it does not declare a path field of its own that could drift from it.

**The connection string is a `SecretStr`.** It is the one credential this service holds
and the only one in the project (D-024.5 keeps it off the core settings object). A plain
`str` would be rendered by every `repr`, every pydantic validation error and every
logged settings dump.
"""

from __future__ import annotations

import re

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from stepkit_api.main import REDOC_VERSION, SWAGGER_UI_VERSION, create_app
from stepkit_api.settings import MAX_UPLOAD_BYTES_DEFAULT, ApiSettings
from stepkit_core.settings import load_settings

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------- AC5


def test_the_settings_read_the_documented_keys_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if the keys are renamed away from the ones `.env.example` documents.

    The value used here is a deliberately fake DSN. No real connection string is written
    into this repository by anything, including its tests.
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/none")
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "12345")

    settings = ApiSettings()  # type: ignore[call-arg]

    assert settings.database_url.get_secret_value().endswith("/none")
    assert settings.max_upload_bytes == 12345


def test_the_upload_limit_defaults_to_the_value_the_template_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A default disagreeing with `.env.example` means the committed template is fiction.

    Fails if either number moves without the other.
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/none")
    monkeypatch.delenv("MAX_UPLOAD_BYTES", raising=False)

    settings = ApiSettings()  # type: ignore[call-arg]

    assert settings.max_upload_bytes == MAX_UPLOAD_BYTES_DEFAULT == 26214400


def test_the_api_settings_wrap_the_core_settings_rather_than_restating_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-024: the package anchors paths, and the HTTP edge does not get a second opinion.

    Fails if `ApiSettings` grows its own `blob_store_path` -- two resolvers for one
    directory is exactly the split that makes the API write page images where the worker
    does not look, with nothing raised.
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/none")

    settings = ApiSettings()  # type: ignore[call-arg]

    assert settings.core.blob_store_path == load_settings().blob_store_path
    assert settings.core.repository_root.is_absolute()
    declared = set(ApiSettings.model_fields)
    assert declared & {"blob_store_path", "vlm_fixture_path", "hosted_vlm_spend_cap_usd"} == set()


def test_the_connection_string_is_not_rendered_by_repr_or_by_a_model_dump(
    api_settings: ApiSettings,
) -> None:
    """Fails the moment `database_url` is typed `str`.

    A settings object reaches a log line sooner or later; the point of `SecretStr` is
    that doing so is not a disclosure.
    """
    secret = api_settings.database_url.get_secret_value()

    assert secret not in repr(api_settings)
    assert secret not in str(api_settings.model_dump())


def test_the_api_settings_declare_no_credential_beyond_the_database(
    api_settings: ApiSettings,
) -> None:
    """The one credential this service holds is the one it cannot work without.

    Fails if an API key is added here instead of to the service that calls the model
    (D-024.5). A name list alone is weak, so the type is asserted too: anything secret
    must be a `SecretStr`, which is where a new credential would have to arrive.
    """
    for name, field in ApiSettings.model_fields.items():
        if name == "database_url":
            continue
        assert field.annotation is not SecretStr, name
        assert not any(
            word in name for word in ("key", "token", "secret", "password", "credential")
        ), name


# ---------------------------------------------------------------------- AC6


async def test_healthz_reports_the_database_as_reachable(client: AsyncClient) -> None:
    """Fails if the check stops naming the database it just queried."""
    response = await client.get("/healthz")

    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok", "database": "ok"}


async def test_healthz_fails_when_the_database_is_unreachable(
    api_settings: ApiSettings,
) -> None:
    """The check must execute a statement, not assert that an engine object exists.

    Fails if `/healthz` returns a constant -- which is the version that passes every
    other test in this file, gets a container marked healthy, and lets the worker start
    against a database that is not there.

    The port is one nothing listens on, so the failure is a connection refusal rather
    than an authentication error: the point is reachability.
    """
    unreachable = api_settings.model_copy(
        update={"database_url": SecretStr("postgresql+asyncpg://nobody@127.0.0.1:1/none")}
    )
    app = create_app(unreachable)

    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as http,
    ):
        response = await http.get("/healthz")

    assert response.status_code == 503, response.text
    assert response.json()["database"] == "unreachable"


async def test_healthz_does_not_disclose_the_connection_string_when_it_fails(
    api_settings: ApiSettings,
) -> None:
    """A driver error carries the DSN, user and host. None of that is a public fact.

    Fails if the handler interpolates the exception into the response body, which is the
    obvious way to make the failure "diagnosable" and the fastest way to publish a
    credential on an unauthenticated route.
    """
    dsn = "postgresql+asyncpg://nobody:hunter2@127.0.0.1:1/none"
    app = create_app(api_settings.model_copy(update={"database_url": SecretStr(dsn)}))

    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as http,
    ):
        body = (await http.get("/healthz")).text

    for leak in ("hunter2", "nobody", "127.0.0.1", "asyncpg"):
        assert leak not in body, leak


async def test_the_openapi_schema_generates_and_describes_every_route(
    client: AsyncClient,
) -> None:
    """Fails if a handler's annotations stop being serialisable -- FastAPI raises while
    building the schema, so a route returning a bare SQLAlchemy object is caught here
    rather than by a client that cannot generate a type."""
    response = await client.get("/openapi.json")

    assert response.status_code == 200, response.text
    schema = response.json()
    assert set(schema["paths"]) == {
        "/guides",
        "/guides/{guide_id}",
        # P0-14. Added to the census, which is what the census is for: this set is
        # exhaustive on purpose, so a new public route cannot appear without somebody
        # writing it down here. Nothing about the assertion is weakened -- it is still
        # an equality over the whole route table.
        "/guides/{guide_id}/qr.png",
        "/player/{slug}",
        # P0-13, added for the same reason and on the same terms: `/g/{slug}` is the
        # server-rendered player page a QR code is meant to open, and `/blobs/{key}`
        # serves the bytes every `image_urls` entry in a document addresses. The
        # assertion is still an equality over the whole route table.
        "/g/{slug}",
        "/blobs/{key}",
        "/healthz",
    }, sorted(schema["paths"])
    assert "202" in schema["paths"]["/guides"]["post"]["responses"]


# -------------------------------------------------- SEC4: the docs pages' third-party JS


async def test_the_docs_page_loads_an_exactly_pinned_swagger_bundle(client: AsyncClient) -> None:
    """FastAPI's default `/docs` loads `swagger-ui-dist@5` from a CDN -- a floating major
    version, fetched by a browser on this service's own origin.

    `pymupdf>=2.0,<3` is pinned for exactly this reason (D-021.6, D-022), and then the
    one script a human operator's browser executes against this origin was left to
    resolve to whatever the CDN serves that day.

    Red if the pin is dropped back to a range: `@5/` and `@5.` are both refused below.
    """
    body = (await client.get("/docs")).text

    assert SWAGGER_UI_VERSION in body, body
    assert re.fullmatch(r"\d+\.\d+\.\d+", SWAGGER_UI_VERSION), SWAGGER_UI_VERSION
    for url in re.findall(r"https://[^\"']+swagger-ui[^\"']*", body):
        assert f"swagger-ui-dist@{SWAGGER_UI_VERSION}/" in url, url


async def test_the_redoc_page_loads_an_exactly_pinned_bundle(client: AsyncClient) -> None:
    """The same defect on the other doc route. Red if only `/docs` is pinned."""
    body = (await client.get("/redoc")).text

    assert REDOC_VERSION in body, body
    assert re.fullmatch(r"\d+\.\d+\.\d+", REDOC_VERSION), REDOC_VERSION
    for url in re.findall(r"https://[^\"']+redoc[^\"']*", body):
        assert f"redoc@{REDOC_VERSION}/" in url, url
