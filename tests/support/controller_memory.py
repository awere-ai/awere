"""The controller-memory measurement of a long turn-based run, in a process of its own.

    python -m tests.support.controller_memory RUN_DIR [--leak BYTES]

The run is paused at equal steps of journal records after a warm-up, and at each pause,
once no call is in flight, the controller's traced memory is read: seven equivalent
boundaries, six windows. One JSON document on standard output: the growth of each window,
the five largest allocation differences of each window, the records the journal still
holds and the receipts each connection still keeps.

The measurement runs in a fresh interpreter so that nothing a test before it left in the
process (interned strings, module caches, allocator arenas, the sizes of global tables)
moves the result: alone and in the suite it measures the same thing. `--leak BYTES`
keeps one bytes object of that size per journal record, so that a test can show that the
check catches a leak.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import itertools
import json
import sys
import tracemalloc
from pathlib import Path
from typing import Any, cast

from awere.attempt import controller as controller_module
from awere.attempt.values import AttemptEngineering
from awere.localrun.run import start_local
from tests.support.sdk_examples import resolver, turn_based_spec

END, WARM, STEP, WINDOWS = 360, 700, 600, 6
"""The run's logical end, the warm-up in journal records, the records per window and
the number of windows."""


def _inject_leak(size: int) -> None:
    kept: list[bytes] = []
    journal = controller_module.RunController._journal

    def leaky(self: Any, records: Any) -> int:
        kept.extend(bytes(size) for _ in records)
        return journal(self, records)

    controller_module.RunController._journal = leaky  # type: ignore[method-assign]


async def measure(root: Path) -> dict[str, Any]:
    local = await start_local(
        turn_based_spec(end=str(END)),
        resolver(),
        root,
        seed=7,
        engineering=AttemptEngineering(backoff_base=0.0),
    )
    controller = local.controller
    store, attempt = controller.store, controller.attempt_id
    task = asyncio.create_task(local.drive())
    traced: list[int] = []
    snapshots: list[tracemalloc.Snapshot] = []
    tracemalloc.start()
    try:
        for boundary in range(WINDOWS + 1):
            while store.last_sequence(attempt) < WARM + boundary * STEP:
                if task.done():
                    raise RuntimeError("the run ended before the last boundary")
                await asyncio.sleep(0.005)
            controller.pause()
            while controller.scheduler.in_flight():
                await asyncio.sleep(0.005)
            gc.collect()
            traced.append(tracemalloc.get_traced_memory()[0])
            snapshots.append(tracemalloc.take_snapshot())
            if boundary < WINDOWS:
                await controller.resume()
        journal = controller.scheduler.journal
        held = len(journal.batches) + len(journal.outputs)
        receipts = [
            len(cast(Any, host).connection._receipts)
            for host in (slot.host for slot in controller.slots.values())
            if host is not None
        ]
    finally:
        tracemalloc.stop()
    await controller.resume()
    await asyncio.wait_for(task, 180)
    await local.finish()
    return {
        "step": STEP,
        "growths": [b - a for a, b in itertools.pairwise(traced)],
        "diffs": [
            [str(stat) for stat in later.compare_to(earlier, "lineno")[:5]]
            for earlier, later in itertools.pairwise(snapshots)
        ],
        "held": held,
        "receipts": receipts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.support.controller_memory")
    parser.add_argument("root", type=Path)
    parser.add_argument("--leak", type=int, default=0, metavar="BYTES")
    options = parser.parse_args(argv)
    if options.leak:
        _inject_leak(options.leak)
    print(json.dumps(asyncio.run(measure(options.root))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
