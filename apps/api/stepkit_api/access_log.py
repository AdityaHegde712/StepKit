"""Keep the one secret in this system out of the access log (M4 sweep, finding 2).

**The slug is a bearer credential and it rides in the URL path.** D-001 ships no
authentication and D-025.5 mints 16 characters over 36 symbols -- 82.7 bits -- as the
only thing between a stranger and a published guide. uvicorn's default access logger
prints the request line, so every scan of `/g/<slug>` wrote that credential to stdout,
to the container's json-file log and to whatever ships it onward. Measured on the
running stack before this existed: `docker logs stepkit-api-1 | grep -c <slug>` returned
17 for one demo guide. A slug is minted once and never rotates, so anyone who can read
those logs holds every published guide permanently.

**A filter, not `--no-access-log`.** Turning the log off costs a real operational
capability -- which addresses are being hit, how often, with what status -- to close a
leak that only needs the path rewritten. `SlugRedactingFilter` replaces the slug with a
short digest of itself: an operator can still see that twelve requests were for the same
guide, and the value in the log cannot be typed into a browser.

**It is registered against a pattern, not against two route literals.** Any path segment
that looks like a public slug is rewritten wherever it appears, so a route added later
that carries one is covered without anybody remembering this module exists. The cost is
that a path segment which merely *looks* like a slug -- a long lowercase alphanumeric
word -- is digested too. On this service's routes nothing else matches: `/healthz`,
`/docs`, `/openapi.json`, `/redoc` and `/guides` are all short or contain a character
outside the charset, and `/blobs/<key>` and `/guides/<uuid>` are checked against the
pattern's 32-character ceiling and the hyphens a UUID carries.

**What this does not do.** It redacts the access log, which is uvicorn's. It is not a
redaction of anything an application logger chooses to pass; D-026.6's rule -- a refusal
logs a fixed token and never the caller's bytes -- is what keeps slugs out of those.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Final

__all__ = ["ACCESS_LOGGER_NAME", "SlugRedactingFilter", "install_slug_redaction", "redact_slugs"]

#: uvicorn's access logger. Named here rather than at the call site so the thing being
#: filtered and the thing being tested are one string.
ACCESS_LOGGER_NAME: Final = "uvicorn.access"

#: `PUBLIC_SLUG_PATTERN` (`domain/slug.py`) as a path segment rather than a whole string.
#: Re-spelled rather than imported because the domain constant is anchored with `^...$`
#: and an anchored pattern cannot match inside a request line; the bounds are the same
#: and `test_access_log.py` asserts a freshly minted slug is matched by this one, so a
#: change to the domain charset is a red test rather than a silent gap.
_SLUG_IN_A_PATH: Final = re.compile(r"(?<=/)[a-z0-9]{8,32}(?=/|$|\?|\s)")

#: How much of the digest is kept. Twelve hex characters is 48 bits: wide enough that two
#: live guides do not collide in one log, and far too narrow to be a credential -- it is
#: the same sizing argument D-026.2 makes for `error_id`.
_DIGEST_CHARACTERS: Final = 12

#: Marks a value as rewritten, so an operator reading the log knows it is a digest and
#: not a slug somebody typed. `#` is not in the slug charset, so a digest can never be
#: mistaken for the thing it replaced.
_DIGEST_PREFIX: Final = "#"


def _digest(match: re.Match[str]) -> str:
    value = match.group(0)
    return _DIGEST_PREFIX + hashlib.sha256(value.encode()).hexdigest()[:_DIGEST_CHARACTERS]


def redact_slugs(text: str) -> str:
    """`text` with every slug-shaped path segment replaced by a digest of itself."""
    return _SLUG_IN_A_PATH.sub(_digest, text)


class SlugRedactingFilter(logging.Filter):
    """Rewrites the request line before the formatter ever sees it.

    A filter and not a formatter: the record is mutated in place, so a deployment that
    swaps in a JSON formatter, or that adds a second handler, cannot reintroduce the
    leak by choosing a different layout. `record.args` is where uvicorn puts the path, so
    both the message template and every string argument are rewritten.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_slugs(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_slugs(each) if isinstance(each, str) else each for each in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                name: redact_slugs(value) if isinstance(value, str) else value
                for name, value in record.args.items()
            }
        return True


def install_slug_redaction(logger_name: str = ACCESS_LOGGER_NAME) -> SlugRedactingFilter:
    """Attach the filter to `logger_name`, at most once, and return it.

    Idempotent because `create_app` is a factory the test suite calls dozens of times,
    and because uvicorn configures its own logging before it imports the factory -- so
    this runs after `dictConfig` and must not stack a filter per application.
    """
    logger = logging.getLogger(logger_name)
    for existing in logger.filters:
        if isinstance(existing, SlugRedactingFilter):
            return existing
    installed = SlugRedactingFilter()
    logger.addFilter(installed)
    return installed
