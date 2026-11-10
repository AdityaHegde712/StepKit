"""One spelling of "this request was refused, and here is the token for it" (D-026.6).

This function was `routers/guides._refuse` until the M4 sweep gave the public **read**
surface a bound of its own. That bound lives in `deps.py`, which `routers/guides.py`
already imports -- so leaving the helper in the router would have meant either an import
cycle or a second, drifting copy of a rule D-026.6 states once: **a refusal is counted,
by a token chosen in code, and nothing the caller sent is ever logged.**

The module is deliberately tiny and depends on nothing in this package. That is what
lets both the write edge and the read edge reach it without either one importing the
other.
"""

from __future__ import annotations

import logging

from fastapi import HTTPException

__all__ = ["refuse"]

logger = logging.getLogger(__name__)


def refuse(code: int, detail: str, reason: str, **headers: str) -> HTTPException:
    """Build a refusal and record that it happened, by a fixed reason token.

    **Nothing a caller sent is logged.** The token is chosen by the call site from a
    closed set, so the line cannot be forged by a filename, a content type or a multipart
    boundary -- CR/LF and ANSI escapes in attacker-chosen strings are two of the five
    leaks `docs/LESSONS.md` L-003 records, and a log line is where they land.

    It exists because SEC1's exploitation loop is upload, poll, read, and step one left
    no trace at all: a 4xx on the upload route was invisible to anything an operator
    could look at afterwards. `reason` is `extra` rather than interpolated so a
    structured sink (P0-11 AC4) can count by it.
    """
    logger.warning(
        "request refused (%s) with %d", reason, code, extra={"reason": reason, "status_code": code}
    )
    return HTTPException(code, detail, headers=headers or None)
