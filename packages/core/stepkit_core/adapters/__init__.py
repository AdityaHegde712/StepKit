"""Concrete implementations of the seams declared in `ports/` (D-008).

One implementation per port in v1, selected by a setting. Adapters depend on `ports/`
and `domain/`; nothing in `ports/` ever imports from here.
"""

from __future__ import annotations
