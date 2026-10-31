"""The pipeline: PLAN.md 2.1's state machine, and the runner that advances it.

    stages.py       the pipeline's shape as data -- successor, job targets, first stage
    transitions.py  the frozen transition table and the two checks that read it
    runner.py       `StageRunner`, which owns the one transaction a stage commits in

Nothing here is a port or an adapter. A stage *implementation* is an ordinary async
function handed to `StageRunner`; `ports/` holds the Protocols those implementations
satisfy, and `adapters/` will hold the implementations themselves from P0-07 onward.
"""

from __future__ import annotations

__all__: list[str] = []
