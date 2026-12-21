"""Catch-up time after a killed host against the length of the history to replay.

Run from the repository root in the development environment::

    uv run python -m benchmarks.catch_up_benchmark --output /path/to/work

A run of one emitter/sink pair of ``tests/support/soak_components`` has one
checkpoint, at logical second 1. The emitter's host kills itself at tick ``K``
(a SIGKILL, once). The controller then brings a fresh host to the state of its
last commit: it restores the snapshot of the checkpoint and replays the journaled
calls since (S10 10.6), so the history to replay grows with ``K``. The benchmark
times the two parts of the catch-up (building the script from the journal, and
executing it: launch, restore, replay) and reports the calls replayed. The
execution is also reported per replayed call.

Results are printed and written as ``catch-up-benchmark.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import shutil
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

from awere.attempt.catchup import Script
from awere.attempt.catchup_run import CatchUpRunner
from awere.attempt.records import CATCH_UP
from awere.attempt.store import RunStore
from awere.localrun.run import STORE
from benchmarks._work import OUTPUT_HELP, new_output
from tests.support.soak import drive_sampled, spec


def _cell(work: Path, kill_at: int) -> dict[str, Any]:
    root = work / f"k{kill_at}"
    marker = work / f"marker-{kill_at}"
    timings: dict[str, float] = {"script": 0.0, "execute": 0.0}
    original_script = CatchUpRunner.script
    original_execute = CatchUpRunner.execute

    def script(self: CatchUpRunner, name: str, stop: int) -> Script:
        if name != "e0":
            return original_script(self, name, stop)
        started = time.perf_counter()
        try:
            return original_script(self, name, stop)
        finally:
            timings["script"] += time.perf_counter() - started

    async def execute(self: CatchUpRunner, name: str, built: Script) -> None:
        if name != "e0":
            await original_execute(self, name, built)
            return
        started = time.perf_counter()
        try:
            await original_execute(self, name, built)
        finally:
            timings["execute"] += time.perf_counter() - started

    with (
        patch.object(CatchUpRunner, "script", script),
        patch.object(CatchUpRunner, "execute", execute),
    ):
        document = spec(
            end=kill_at // 10 + 5,
            checkpoints=("1",),
            kill_at=kill_at,
            marker=str(marker),
        )
        driven = asyncio.run(
            drive_sampled(document, root, interval=5.0, store_size=False)
        )
    if driven.result is None or driven.result.state != "succeeded":
        raise RuntimeError(f"the run at kill tick {kill_at} did not succeed")
    replayed = 0
    with RunStore(root / STORE, read_only=True) as store:
        for attempt, _ in store.attempts():
            for _, record in store.iterate(attempt):
                if (
                    record.record_type == CATCH_UP
                    and record.payload["phase"] == "finished"
                    and record.payload["instance"] == "e0"
                ):
                    replayed += len(record.payload["executions"])  # type: ignore[arg-type]
    if not marker.is_file() or replayed == 0:
        raise RuntimeError(
            f"no completed emitter catch-up with replayed calls at tick {kill_at}"
        )
    cell = {
        "kill_at_tick": kill_at,
        "replayed_calls": replayed,
        "script_seconds": timings["script"],
        "execute_seconds": timings["execute"],
        "catch_up_seconds": timings["script"] + timings["execute"],
        "drive_seconds": driven.drive_seconds,
    }
    shutil.rmtree(root)
    marker.unlink()
    return cell


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, help=OUTPUT_HELP, required=True)
    parser.add_argument(
        "--ticks", type=int, nargs="+", default=[100, 1000, 3000, 10000, 30000]
    )
    arguments = parser.parse_args()
    work = new_output(parser, arguments.output)
    cells = [_cell(work, ticks) for ticks in arguments.ticks]
    results = {
        "python": platform.python_version(),
        "machine": platform.platform(),
        "cells": cells,
    }
    (work / "catch-up-benchmark.json").write_text(
        json.dumps(results, indent=2, sort_keys=True) + "\n"
    )
    print(
        f"{'kill tick':>9} {'replayed':>9} {'script s':>9} {'execute s':>10} {'ms/call':>8}"
    )
    for c in cells:
        per = 1000 * c["execute_seconds"] / c["replayed_calls"]
        print(
            f"{c['kill_at_tick']:9d} {c['replayed_calls']:9d} {c['script_seconds']:9.2f} "
            f"{c['execute_seconds']:10.2f} {per:8.2f}"
        )


if __name__ == "__main__":
    main()
