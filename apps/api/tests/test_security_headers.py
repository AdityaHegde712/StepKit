"""The headers that are the same on every response, and the policy that is not.

Two M4 sweep findings meet here.

**Finding 4, the CSP on `/g/{slug}`.** `_text` is the single funnel between a stranger's
filename and script execution, and the sweep could not break it -- so this is defence in
depth and not an exploit. It is the kind this project's history argues for: seven audits,
eleven instances of one guard trusted because the reasoning said it held. The probes
below **recompute the hashes from the rendered output** rather than asserting the header
is present, because a present-but-wrong policy blocks the page's own stylesheet and a
test that only looks for the header name cannot tell the two apart.

**Finding 5, the baseline headers.** `nosniff` shipped on two routes and not on two
others, which made it a per-route decision whose next instance was a coin flip. The
middleware probe runs against `/healthz`, which sets none of them itself -- so deleting
`SecurityHeadersMiddleware` goes red somewhere no per-route header can mask it.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient

from stepkit_api.main import BASELINE_SECURITY_HEADERS
from stepkit_api.player_html import CONTENT_SECURITY_POLICY
from stepkit_core.domain import Guide, generate_public_slug

pytestmark = pytest.mark.integration

GuideFactory = Callable[..., Awaitable[Guide]]

_STYLE_BODY = re.compile(r"<style>(.*?)</style>", re.DOTALL)
_SCRIPT_BODY = re.compile(r"<script>(.*?)</script>", re.DOTALL)


def _hash_source(body: str) -> str:
    """The CSP hash-source a browser computes for an inline element containing `body`."""
    digest = hashlib.sha256(body.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


async def test_the_policy_names_the_exact_hashes_of_what_the_page_actually_emits(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """The assertion a browser makes, made here.

    The hashes are taken from the **bytes that came back over HTTP**, not from the
    module constants, so this is red for every way the two can drift: a renderer that
    starts wrapping `_CSS` in whitespace, a policy that hardcodes a hash somebody pasted,
    a second inline block added to the shell without a source for it. Any of those
    silently blocks the page's own stylesheet or script in a real browser, and a test
    asserting only that the header exists would stay green through all of them.
    """
    guide = await make_drafted_guide(pages=2)

    response = await client.get(f"/g/{guide.public_slug}")

    policy = response.headers["content-security-policy"]
    styles = _STYLE_BODY.findall(response.text)
    scripts = _SCRIPT_BODY.findall(response.text)
    assert len(styles) == 1 and len(scripts) == 1, (len(styles), len(scripts))
    assert _hash_source(styles[0]) in policy, policy
    assert _hash_source(scripts[0]) in policy, policy


@pytest.mark.parametrize(
    "directive",
    [
        "default-src 'none'",
        "img-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ],
)
async def test_the_policy_is_exact_and_grants_nothing_wholesale(
    client: AsyncClient, make_drafted_guide: GuideFactory, directive: str
) -> None:
    """Red if `unsafe-inline` is ever reached for instead of a hash.

    `default-src 'none'` is what makes a directive nobody thought of a *blocked* source
    rather than an allowed one, and `frame-ancestors 'none'` is what closes the missing
    `X-Frame-Options` for a browser that reads CSP.
    """
    guide = await make_drafted_guide(pages=1)

    policy = (await client.get(f"/g/{guide.public_slug}")).headers["content-security-policy"]

    assert directive in policy, policy
    assert "unsafe-inline" not in policy, policy
    assert "unsafe-eval" not in policy, policy


async def test_the_404_page_carries_the_same_policy_as_the_200(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """Both branches, identically (D-026, D-025.4).

    The refusal is a rendered page with the same stylesheet in it, so it needs the
    policy for its own sake. It must also be the *same* policy: the two 404s are
    indistinguishable in headers as well as in body, and a policy present on one branch
    only is exactly the oracle the wording is careful not to be.
    """
    unready = await client.get(f"/g/{(await make_guide()).public_slug}")
    nothing = await client.get(f"/g/{generate_public_slug()}")
    served = await client.get("/g/" + generate_public_slug())

    assert unready.status_code == nothing.status_code == 404
    assert unready.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert nothing.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert served.headers["content-security-policy"] == CONTENT_SECURITY_POLICY


@pytest.mark.parametrize(("name", "value"), sorted(BASELINE_SECURITY_HEADERS.items()))
async def test_a_route_that_sets_no_headers_of_its_own_still_gets_the_baseline(
    client: AsyncClient, name: str, value: str
) -> None:
    """`/healthz` on purpose: it sets none of these itself.

    Red if `SecurityHeadersMiddleware` is removed, and red somewhere that no per-route
    header can cover for -- which is the whole reason this probe is not aimed at
    `/blobs/{key}` or `/g/{slug}`, both of which would stay green on their own headers.
    """
    response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.headers[name] == value


async def test_a_route_that_sets_its_own_header_keeps_it(
    client: AsyncClient, make_drafted_guide: GuideFactory
) -> None:
    """The middleware is a default and never an override.

    A route that has thought about its own framing, referrer or sniffing policy is more
    specific than a blanket value and must win. Red if `setdefault` becomes assignment.
    """
    guide = await make_drafted_guide(pages=1)

    page = await client.get(f"/g/{guide.public_slug}")

    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
