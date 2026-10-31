"""Vision-language model access (D-005).

This is the one port with three implementations rather than one: `LocalVlmClient`,
`HostedVlmClient` and `FixtureVlmClient`, which D-005 makes the only client the test
suite may construct. D-008's "one implementation per Protocol" is a rule about not
building machinery for hypothetical implementations; three that all exist and are all
exercised by one shared contract suite is the case D-005 already argued and accepted.

**Async.** Local inference occupies the GPU for seconds and the hosted path is an HTTP
call. Both must yield the event loop or one step stalls the whole worker.

The response is a plain `str`. Per-call cost and latency accounting (D-012) is
deliberately *not* on this signature: it is a Phase 2 concern, and inventing the
usage type now is the speculative generality D-008 forbids. Phase 2 widens the return
type when it has a real caller for it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable


@runtime_checkable
class VlmClient(Protocol):
    """A multimodal completion endpoint."""

    async def complete(self, prompt: str, images: Sequence[bytes]) -> str:
        """Return the model's text response to `prompt` over `images`.

        `images` may be empty, which is a text-only call. The client owns retries and
        its own timeout; a caller cannot tell a local model from a hosted one here,
        and that is what lets D-005's fixture replay substitute for either.
        """
        ...
