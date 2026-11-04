"""Ports: the seams of the pipeline, and nothing else.

Every seam in PLAN.md 2.2 sits behind a `typing.Protocol` here, with exactly one
concrete implementation in `adapters/` selected by a setting (D-008). Not every
*status* in PLAN.md 2.1 has one: DRAFTED is assembly over rows the earlier stages
already wrote (P0-09) and PUBLISHED is a human action, so neither is a swappable
seam and neither is meant to be. Structural, not
inheritance: an adapter satisfies a port by having the right methods, never by
subclassing one. **Forbidden in this package:** plugin registries, config DSLs, ABCs
with template-method hooks, `**kwargs` escape hatches -- and any executable
*definition*: every function and method body here, including a `@property` or a
validator on the two value objects below, is exactly `...`; every class is a
`Protocol`, a Pydantic model or a `StrEnum`; there are no module-level `def`s; and
nothing defined here structurally satisfies a port. The four AC4 guards in
`packages/core/tests/test_ports.py` enforce exactly that list mechanically. What they
do not reach is a bare module-level *statement* with a side effect -- `_REGISTRY["png"]
= "image/png"` after a plain assignment passes all four. That shape stays out by
convention, not by test: it is nobody's accident, and a fifth signal was judged a worse
trade than an honest docstring.

Layering. `ports/` may import `domain/`; `domain/` may never import `ports/`. The two
value objects this package adds, `BlobRef` and `JobRecord`, live here rather than in
the domain because neither is part of the assembly-manual vocabulary -- one describes
storage, the other scheduling -- and admitting them to `domain/` would blunt the
dependency-free guard in `tests/test_environment.py`.

Async. Every port method is a coroutine except `BlobStore.url`, which derives an
address and performs no I/O. Each module docstring states its own reasoning.

    Ingestor        PDF -> Page rasters                 RASTERIZED
    LayoutAnalyzer  page image -> classified Regions    LAID_OUT
    StepSegmenter   Regions -> ordered Steps            SEGMENTED
    PartExtractor   part table -> Parts                 ENRICHED
    StepEnricher    Step -> instruction text            ENRICHED
    VlmClient       the model behind the two above
    BlobStore       content-addressed bytes (D-011)
    JobQueue        durable scheduling (D-006)
"""

from __future__ import annotations

from .blobstore import CONTENT_TYPE_PATTERN, BlobRef, BlobStore
from .enricher import PartExtractor, StepEnricher
from .ingestor import Ingestor
from .layout import LayoutAnalyzer
from .queue import JobQueue, JobRecord, JobState
from .segmenter import StepSegmenter
from .vlm import VlmClient

__all__ = [
    "CONTENT_TYPE_PATTERN",
    "BlobRef",
    "BlobStore",
    "Ingestor",
    "JobQueue",
    "JobRecord",
    "JobState",
    "LayoutAnalyzer",
    "PartExtractor",
    "StepEnricher",
    "StepSegmenter",
    "VlmClient",
]
