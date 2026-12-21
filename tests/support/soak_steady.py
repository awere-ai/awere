"""The steady-state soak workload, driven and sampled in a process of its own.

    python -m tests.support.soak_steady RUN_DIR SECONDS OUT.json [--leak BYTES]

Two emitter/sink pairs run for SECONDS logical seconds at the top of the design envelope
(`tests/soak/test_soak_steady_state.py` says what it checks). The run is driven by
`drive_sampled` with tracemalloc on, and OUT.json receives the run's end state, the
drive's wall seconds and every sample.

The measurement runs in a fresh interpreter so that nothing a test before it left in the
process (interned strings, module caches, allocator arenas, the sizes of global tables)
moves the controller's traced memory: alone and in the soak tier it measures the same
thing. `--leak BYTES` keeps a bytes object of that size for every object the framework
receives, so that a run can show that the check catches a leak of object bookkeeping.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

from tests.support.soak import drive_sampled, every, spec


def document(seconds: int) -> dict[str, Any]:
    return spec(
        end=seconds,
        pairs=2,
        checkpoints=every(5, seconds),
        payload=1024,
        state_items=2000,
        mutate=5,
        blob_bytes=64 * 1024,
        blob_every=10,
        evidence=True,
        sink_evidence=True,
    )


def _inject_leak(size: int) -> None:
    from awere.base.protocol import objects

    kept: list[bytes] = []
    commit = objects.ObjectExchange._commit

    async def leaky(self: Any, incoming: Any) -> None:
        kept.append(bytes(size))
        await commit(self, incoming)

    objects.ObjectExchange._commit = leaky  # type: ignore[method-assign]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.support.soak_steady")
    parser.add_argument("root", type=Path)
    parser.add_argument("seconds", type=int)
    parser.add_argument("out", type=Path)
    parser.add_argument("--leak", type=int, default=0, metavar="BYTES")
    options = parser.parse_args(argv)
    if options.leak:
        _inject_leak(options.leak)
    driven = asyncio.run(
        drive_sampled(
            document(options.seconds),
            options.root,
            interval=5.0,
            timeout=3600,
            trace=True,
        )
    )
    options.out.write_text(
        json.dumps(
            {
                "state": None if driven.result is None else driven.result.state,
                "drive_seconds": driven.drive_seconds,
                "samples": [dataclasses.asdict(s) for s in driven.samples],
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
