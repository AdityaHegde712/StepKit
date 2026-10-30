"""StepKit HTTP service.

Owns the external surface: manual upload, guide status, the player read-API and QR
issuance. All domain logic lives in `stepkit_core`; this package is transport only.

Populated by task P0-10.
"""

from __future__ import annotations

from importlib.metadata import version

__version__ = version("stepkit-api")

__all__ = ["__version__"]
