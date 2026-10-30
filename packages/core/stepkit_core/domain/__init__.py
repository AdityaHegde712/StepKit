"""Domain models for StepKit.

This layer is deliberately dependency-free: it imports Pydantic and the standard
library, and nothing else. `tests/test_environment.py` fails the build if SQLAlchemy
or FastAPI ever leak in here, because the moment they do, every test that touches a
domain model starts needing a database.

Populated by task P0-02.
"""

from __future__ import annotations

__all__: list[str] = []
