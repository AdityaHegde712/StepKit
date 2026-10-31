"""Persistence for the domain: SQLAlchemy mappings, repositories and the session.

Nothing here is a port. `store/` *implements* `ports/` structurally (D-008): P0-05's
`JobQueue` lives beside these repositories and shares their `AsyncSession`, which is the
whole of the D-015.5 transaction mechanism. There is no registry and no ABC.

Importing this package is deliberately cheap and connects to nothing: `session.py` builds
an engine only when asked.
"""

from __future__ import annotations

__all__: list[str] = []
