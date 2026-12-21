"""The engine's journal and framework state of a run, as one digest.

`tests/unit/test_sched_journal_bytes.py` pins these digests for the run cases of
the scheduling vectors that have no routes, so that a change of the scheduler shows
whether it changed a single byte that a run without network time writes.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import cast

from awere.base.canonical import canonical_bytes
from awere.schedule.records import pair
from tests.support.schedule_harness import (
    Executor,
    drive,
    executor_from_case,
    run_schedule,
)


def journal_document(executor: Executor) -> dict[str, object]:
    """Every record of the engine journal in commit order, the end record and the
    final framework state."""
    journal = executor.journal()
    scheduler = executor.scheduler
    end = scheduler.end
    return {
        "batches": [b.to_json() for b in journal.batches],
        "outputs": [o.to_json() for o in journal.outputs],
        "drops": [d.to_json() for d in journal.drops],
        "ends": [e.to_json() for e in journal.ends],
        "dynamic_instances": [p.to_json() for p in journal.dynamic_instances],
        "cuts": [c.to_json() for c in journal.cuts],
        "cancels": [list(c) for c in journal.timer_cancels_unknown],
        "late": [
            [[pair(key[0]), key[1], key[2]], identifier]
            for key, identifier in journal.late_deliveries
        ],
        "end": None if end is None else end.to_json(),
        "state": scheduler.state(include_flights=True),
    }


def run_digest(case: Mapping[str, object], seed: int | None = None) -> str:
    """The SHA-256 of the canonical journal document of one run of a case."""
    executor = executor_from_case(case)
    schedule = cast(list[list[object]] | None, case.get("schedule"))
    if schedule is not None:
        run_schedule(executor, schedule)
        drive(executor)
    else:
        bounds = cast(str, case.get("bounds", "max"))
        drive(executor, seed=seed, bounds=bounds if seed is not None else "max")
    return hashlib.sha256(canonical_bytes(journal_document(executor))).hexdigest()
