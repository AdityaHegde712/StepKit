"""The composition root: which `GuideStatus` a job targets, and which callable runs it.

**This is the layering decision TASKS.md's "OPEN BEFORE P0-11" note asks for, resolved as
option A.** All three adapters import `StageFn` from `stepkit_core.pipeline.runner`
(`pdf.py`, `passthrough.py`, `one_page_one_step.py`), so the arrow already runs
`adapters/ -> pipeline/ -> store/`. A stage map under `pipeline/` would have to import
`adapters/`, closing that into a cycle. A registry in `pipeline/` is forbidden outright
(D-008), and moving `StageFn` to `ports/` is impossible because it names
`StageOutputRepository` and `StageOutput`, which are concrete `store/` types `ports/` may
not reference. So the map lives **here**, in the worker, which is outside both packages
and is the only component that has to know every stage at once. Recorded as D-027.

**ENRICHED has no adapter in Phase 0, and that is PLAN.md's plan, not a gap.** Phase 0 is
"no VLM at all": `VlmStepEnricher` arrives in Phase 2. But ENRICHED is a stage target
(`STAGE_SUCCESSOR`), so a worker without an implementation for it raises `LookupError`
and the guide stalls one hop short of DRAFTED. `no_enrichment_stage` is therefore a real
stage that produces nothing -- which, routed through `StageOutputRepository.replace`,
deletes any `parts` rows and resets `steps.instruction_text` to `None` (D-017.3). That is
exactly right for a stage that ran and found nothing: D-014.4 reserves `None` for "no
enricher has run", and a Phase 0 guide has had none.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from stepkit_core.adapters.ingest import PdfIngestor
from stepkit_core.adapters.ingest.pdf import rasterize_stage
from stepkit_core.adapters.layout.passthrough import PassthroughLayoutAnalyzer, layout_stage
from stepkit_core.adapters.segment.one_page_one_step import OnePageOneStepSegmenter, segment_stage
from stepkit_core.domain import Guide, GuideStatus
from stepkit_core.pipeline.draft import draft_stage
from stepkit_core.pipeline.runner import StageFn
from stepkit_core.ports import BlobStore
from stepkit_core.store.repositories import StageOutput, StageOutputRepository

__all__ = ["build_stages", "no_enrichment_stage"]


def no_enrichment_stage() -> StageFn:
    """Phase 0's ENRICHED: a stage that runs, reads nothing and produces nothing.

    Written as a factory returning a closure, like every other stage in the project
    (D-020.4), so the map below reads uniformly and so Phase 2 replaces this line with
    `enrich_stage(VlmStepEnricher(client))` and changes nothing else.

    It must return an empty `StageOutput` rather than being omitted from the map: the
    empty output is what makes the stage *idempotent* under D-007. A re-run clears the
    parts and the instruction text a previous run wrote, so re-running ENRICHED after
    Phase 2 is swapped out again leaves no Phase 2 prose attached to Phase 0 parts.
    """

    async def enrich(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        del guide, outputs
        return StageOutput()

    return enrich


def build_stages(blobs: BlobStore) -> Mapping[GuideStatus, StageFn]:
    """Every stage a job may target, paired with the callable that runs it.

    Keyed by `GuideStatus` because D-015.3 makes a job's `stage` the status it drives the
    guide *into*; `pipeline.stages.STAGE_TARGETS` is the set this must cover, and
    `test_loop.py` asserts the two agree rather than trusting this list to stay complete.

    `MappingProxyType` for `STAGE_SUCCESSOR`'s reason (B-012): a mapping handed to a
    long-lived object is shared state, and a mutation of it is invisible at the point it
    matters.
    """
    return MappingProxyType(
        {
            GuideStatus.RASTERIZED: rasterize_stage(PdfIngestor(blobs)),
            GuideStatus.LAID_OUT: layout_stage(PassthroughLayoutAnalyzer(), blobs),
            GuideStatus.SEGMENTED: segment_stage(OnePageOneStepSegmenter()),
            GuideStatus.ENRICHED: no_enrichment_stage(),
            GuideStatus.DRAFTED: draft_stage(blobs),
        }
    )
