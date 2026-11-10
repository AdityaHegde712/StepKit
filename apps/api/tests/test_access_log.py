"""The slug must not survive a trip through the access log (M4 sweep, finding 2).

**Asserted on emitted output, never on the filter being installed.** A test that checks
`isinstance(logger.filters[0], SlugRedactingFilter)` asserts that somebody typed a line,
which is the same vacuous shape as the `CORRELATION_KEYS` finding recorded under P0-11:
it cannot tell a filter that runs from a filter that is attached to the wrong logger,
reads the wrong attribute, or is shadowed by a formatter. So every probe below formats a
record through a real handler and reads the string that came out.

The call these reproduce is uvicorn's own, verbatim from
`uvicorn/protocols/http/h11_impl.py`:

    self.access_logger.info('%s - "%s %s HTTP/%s" %d', client, method, path, version, code)

-- which is why the path arrives in `record.args` and not in `record.msg`, and why the
filter rewrites both.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Iterator

import pytest
from fastapi import FastAPI

from stepkit_api.access_log import (
    ACCESS_LOGGER_NAME,
    SlugRedactingFilter,
    install_slug_redaction,
)
from stepkit_core.domain import generate_public_slug

#: uvicorn's access line, exactly as it calls it. Kept as a template rather than a
#: formatted string so the probe exercises the `record.args` path the real logger uses.
ACCESS_LINE = '%s - "%s %s HTTP/%s" %d'


@pytest.fixture
def access_log(app: FastAPI) -> Iterator[io.StringIO]:
    """uvicorn's access logger with a handler whose output the test can read.

    `app` is requested so `create_app` has run and installed the filter the way a
    deployment gets it -- the registration under test is the real one, not one the
    fixture arranges.
    """
    assert app is not None
    logger = logging.getLogger(ACCESS_LOGGER_NAME)
    sink = io.StringIO()
    handler = logging.StreamHandler(sink)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    previous_level, previous_propagate = logger.level, logger.propagate
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        yield sink
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate


def _log(path: str) -> None:
    logging.getLogger(ACCESS_LOGGER_NAME).info(
        ACCESS_LINE, "10.0.0.5:51000", "GET", path, "1.1", 200
    )


@pytest.mark.parametrize(
    "template", ["/g/{slug}", "/player/{slug}", "/some/route/added/later/{slug}"]
)
def test_a_slug_never_reaches_the_access_log(access_log: io.StringIO, template: str) -> None:
    """The leak itself, on the two routes that carry a slug today and on one that does not exist.

    **Red if `install_slug_redaction()` is removed from `create_app`** -- proven by
    deleting that call and watching every case here fail with the slug in the line.

    The third case is the point of registering against a pattern rather than against
    `/g/` and `/player/`: a future route that carries a slug is covered by being a route,
    not by somebody remembering this module.
    """
    slug = generate_public_slug()

    _log(template.format(slug=slug))

    emitted = access_log.getvalue()
    assert emitted.strip(), "nothing was logged, so this proves nothing"
    assert slug not in emitted, emitted


def test_what_replaces_the_slug_still_correlates_two_requests_for_one_guide(
    access_log: io.StringIO,
) -> None:
    """Losing the log entirely was the alternative, and this is what was bought instead.

    Red if the slug is replaced by a constant, or by anything that changes between two
    requests for the same guide: an operator must still be able to count hits per guide.
    """
    slug = generate_public_slug()

    _log(f"/g/{slug}")
    _log(f"/g/{slug}?step=4")

    first, second = access_log.getvalue().strip().splitlines()
    assert slug not in first and slug not in second
    digest = first.split()[3].split("?")[0]
    assert digest.startswith("/g/#"), first
    assert digest in second, (first, second)


def test_two_guides_are_two_different_lines(access_log: io.StringIO) -> None:
    """Red if the redaction collapses every guide into one token, which would make the
    surviving log useless for the only thing it was kept for."""
    one, other = generate_public_slug(), generate_public_slug()

    _log(f"/g/{one}")
    _log(f"/g/{other}")

    first, second = access_log.getvalue().strip().splitlines()
    assert first.split()[3] != second.split()[3], (first, second)


def test_the_rest_of_the_request_line_is_untouched(access_log: io.StringIO) -> None:
    """The filter rewrites a path segment and nothing else.

    Red if it ever starts eating the client address, the method or the status -- an
    access log that cannot say what happened is the `--no-access-log` outcome arrived at
    by accident.
    """
    _log(f"/g/{generate_public_slug()}")

    emitted = access_log.getvalue()
    assert "10.0.0.5:51000" in emitted
    assert '"GET ' in emitted
    assert "HTTP/1.1" in emitted
    assert emitted.rstrip().endswith("200")


@pytest.mark.parametrize(
    "path",
    [
        "/healthz",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/guides",
        "/guides/0a4e9b22-1f2e-4a31-9a0a-2d8f6c3b9e11",
        "/guides/0a4e9b22-1f2e-4a31-9a0a-2d8f6c3b9e11/qr.png",
        "/blobs/" + "a" * 64,
    ],
)
def test_a_path_that_carries_no_slug_is_logged_as_it_arrived(
    access_log: io.StringIO, path: str
) -> None:
    """The cost of matching a shape rather than a route, measured.

    Every path this service actually serves that does not carry a slug must survive
    unchanged. Red if the pattern widens enough to digest a blob key, a UUID or a
    documentation route -- at which point the log stops naming what was requested.
    """
    _log(path)

    assert path in access_log.getvalue(), access_log.getvalue()


def test_the_filter_is_attached_once_however_many_apps_are_built() -> None:
    """`create_app` is a factory the suite calls dozens of times.

    Red if `install_slug_redaction` stops being idempotent: a filter per application is
    a leak of a different kind, and the rewriting would be applied repeatedly.
    """
    install_slug_redaction()
    install_slug_redaction()

    logger = logging.getLogger(ACCESS_LOGGER_NAME)
    attached = [each for each in logger.filters if isinstance(each, SlugRedactingFilter)]
    assert len(attached) == 1, logger.filters
