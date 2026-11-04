"""The published payload: one guide, flattened into what a player renders (P0-09).

`GuideDocument` is the single object `/g/{slug}` resolves to. It is deliberately *not*
the aggregate: no page sizes, no bounding boxes, no blob keys, no ids below the guide.
Those are pipeline facts, and a player that received them would be able to depend on
them. What it gets is an ordered list of steps, each with the text to show and the
addresses of the pictures to show it with.

**Everything here is frozen, and the collections are tuples.** `frozen=True` on a model
holding a `list` is frozen in name only -- `document.steps.append(...)` succeeds and the
published payload changes underneath an already-printed QR code. That is this project's
recurring shape (M1 finding C2, D-014.5), so the immutability is structural: tuples, all
the way down, with a probe that tries to mutate each one.

**Timestamps are normalised to UTC here, and only here.** D-014.2 keeps the original
offset on every other model, and D-014's own consequence note spells out the price: two
payloads for the same instant differ textually. For a working `Guide` that is harmless.
For this model it is not -- the payload is stored once, compared byte for byte across a
re-publish (P0-09 AC6) and pinned by a golden file (AC3) -- so the canonical form belongs
in the model rather than in whoever happens to render it. Recorded as **D-023**.

**Gaps and duplicates are a whole-collection property, and this is the only place that
can see one.** `Step.ordinal` is `gt=0` per row (D-014), which cannot notice that rows 1,
2 and 4 were written. The rule lives on the model rather than in the assembler so it also
holds for a document read back out of a `guide_versions` row -- a payload written by a
migration or by a future admin tool is rejected on the way out, not trusted because of
where it came from.

What this model deliberately does **not** check is that a step has at least one image.
That failure has a page number attached to it, and the page is not in the document; only
`pipeline/draft.py` holds the rows to name it. Duplicating a weaker version of the check
here would mean the useless message is the one a reviewer sees.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import UTC
from typing import Self

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from ._base import DomainModel
from .slug import PUBLIC_SLUG_PATTERN

__all__ = ["DocumentPart", "DocumentStep", "GuideDocument"]


class DocumentPart(DomainModel):
    """One hardware item, as the player lists it.

    No `id` and no `guide_id`: inside a document, a part is identified by its position in
    the list it is rendered from, and a row id would be a pipeline fact leaking into a
    public payload. Empty in Phase 0; `VlmPartExtractor` fills it in Phase 2.
    """

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    identifier: str | None = None


class DocumentStep(DomainModel):
    """One screen of the player: a number, a sentence, and the pictures.

    `instruction` is `str | None` and carries `Step.instruction_text` verbatim, **not**
    `Step.display_instruction`. D-014.4 is the reason: `None` means no enricher has run,
    and writing the `"[not yet enriched]"` placeholder into the payload would make an
    unenriched Phase 0 guide indistinguishable from one a Phase 2 model enriched to that
    exact string. The player substitutes the placeholder at render time, where the
    substitution is visible and reversible.

    `image_urls` are addresses from `BlobStore.url`, never blob keys and never paths
    (D-021.4). They are a tuple because this model is frozen and a list would not be.
    """

    model_config = ConfigDict(frozen=True)

    ordinal: int = Field(gt=0)
    instruction: str | None = None
    image_urls: tuple[str, ...] = ()


class GuideDocument(DomainModel):
    """The whole payload a `GuideVersion` freezes and a player consumes (AC1).

    Field order is part of the contract: it is the key order of the JSON, which the
    golden file pins and which a client is entitled to read in the same shape every time.
    """

    model_config = ConfigDict(frozen=True)

    guide_id: uuid.UUID
    # Constrained here as well as on `Guide`, for D-014.3's reason: this copy is durable
    # and reaches the public route `/g/{slug}` and a printed QR code, and a constraint
    # belongs wherever the value persists rather than only where it was minted.
    public_slug: str = Field(pattern=PUBLIC_SLUG_PATTERN)
    source_filename: str = Field(min_length=1)
    created_at: AwareDatetime
    steps: tuple[DocumentStep, ...] = ()
    parts: tuple[DocumentPart, ...] = ()

    @field_validator("created_at")
    @classmethod
    def _timestamps_are_canonical_utc(cls, value: AwareDatetime) -> AwareDatetime:
        """Normalise to UTC so one instant has one spelling (D-023; see the module docstring).

        Converted rather than rejected: the offset carries no information this payload
        needs, and refusing a perfectly valid `Guide.created_at` because it was stored
        with one would push the conversion onto every caller.
        """
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _step_ordinals_are_one_to_n(self) -> Self:
        """Steps are numbered 1..n, each exactly once (AC2).

        Duplicates are reported before gaps because `[1, 2, 2, 4]` is both, and the
        duplicate is the cause: two rows claim one position and a third went missing as a
        result. A reviewer told "ordinal 3 is missing" would go looking for the wrong
        thing.

        An empty document passes this rule vacuously, and is refused by
        `pipeline/draft.py` instead -- "this guide produced nothing" is a different
        failure from "these steps are misnumbered", and it has a different remedy.
        """
        ordinals = [step.ordinal for step in self.steps]
        repeated = sorted(
            (ordinal, count) for ordinal, count in Counter(ordinals).items() if count > 1
        )
        if repeated:
            ordinal, count = repeated[0]
            raise ValueError(
                f"step ordinal {ordinal} appears {count} times; a guide's steps are "
                f"numbered 1..{len(ordinals)}, each exactly once (got {ordinals})"
            )
        missing = sorted(set(range(1, len(ordinals) + 1)) - set(ordinals))
        if missing:
            raise ValueError(
                f"step ordinal {missing[0]} is missing; a guide's steps are numbered "
                f"1..{len(ordinals)} with no gaps (got {ordinals})"
            )
        return self
