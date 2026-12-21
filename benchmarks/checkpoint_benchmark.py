"""Checkpoint capture and restore time against component state size.

Run from the repository root in the development environment::

    uv run python -m benchmarks.checkpoint_benchmark --output /path/to/work

One emitter/sink pair of ``tests/support/soak_components`` runs while the emitter
keeps state of a given size in one of two shapes the Python SDK captures (the state
is several entries: the small attributes together, each large attribute, the buckets
of a large map; before ``awere.sdk-state-3`` it was one entry, at most 256 MiB):

* ``bytes``: a text attribute of ``--bytes`` characters (one binary entry, which never
  changes, next to the counter that does);
* ``nested``: a map of ``--items`` nested objects, each of which the emitter
  rewrites in part at every tick (many small values, split into buckets by key).

For each state the benchmark takes three on-demand checkpoints of the running
attempt (the first has nothing to share with an earlier one), reports the time of
each, the bytes the store grows by and the peak host resident memory, and then
times ``restore`` of the last checkpoint (a new attempt: host launch, restore of
the state, replay of the framework state). The row of the smallest state is the
fixed cost to subtract.

Results are printed and written as ``checkpoint-benchmark.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import shutil
import time
from pathlib import Path
from typing import Any, TypedDict

from awere import runs
from benchmarks._work import OUTPUT_HELP, new_output
from tests.support.soak import (
    ROOT,
    descendants,
    pool,
    rss,
    spec,
    tree_size,
)

MIB = 1 << 20
CHECKPOINT_TIMEOUT = 300


class StateSize(TypedDict, total=False):
    state_bytes: int
    state_items: int


async def _settle(live: runs.Run, ticks: int) -> None:
    controller = live._local.controller
    while controller.scheduler.tau("e0").t_ticks < ticks * live.lock.timebase // 10:
        await asyncio.sleep(0.01)


async def _cell(work: Path, name: str, state: StateSize) -> dict[str, Any]:
    root = work / name
    document = spec(end=100000, pairs=1, **state)
    live = await runs.start(document, root, pool=pool(), base=ROOT, seed=1)
    task = asyncio.create_task(live.drive())
    cell: dict[str, Any] = {"state": state, "checkpoints": []}
    names: list[str] = []
    me = os.getpid()
    try:
        for index in range(3):
            ticks = 20 * (index + 1)
            progress = asyncio.create_task(_settle(live, ticks))
            try:
                done, _ = await asyncio.wait(
                    (progress, task),
                    timeout=CHECKPOINT_TIMEOUT,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if task in done:
                    await task
                    raise RuntimeError(f"the run stopped before checkpoint {index + 1}")
                if progress not in done:
                    raise TimeoutError(f"the emitter did not reach tick {ticks}")
                await progress
            finally:
                if not progress.done():
                    progress.cancel()
                await asyncio.gather(progress, return_exceptions=True)
            before = tree_size(root)
            started = time.perf_counter()
            async with asyncio.timeout(CHECKPOINT_TIMEOUT):
                info = await live.checkpoint()
            seconds = time.perf_counter() - started
            names.append(info.name)
            cell["checkpoints"].append(
                {
                    "seconds": seconds,
                    "store_growth_bytes": tree_size(root) - before,
                    "host_rss": max((rss(p) for p in descendants(me)), default=0),
                    "controller_rss": rss(me),
                }
            )
        live.stop(now=True)
        await asyncio.wait_for(task, CHECKPOINT_TIMEOUT)
    except BaseException as error:
        try:
            async with asyncio.timeout(CHECKPOINT_TIMEOUT):
                if not task.done():
                    live.stop(now=True)
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await live.finish()
        except Exception as cleanup_error:
            error.add_note(f"Stopping the benchmark run failed: {cleanup_error}")
        raise
    async with asyncio.timeout(CHECKPOINT_TIMEOUT):
        await live.finish()
    started = time.perf_counter()
    restored = await runs.restore(root, checkpoint=names[-1], pool=pool())
    cell["restore_seconds"] = time.perf_counter() - started
    cell["restore_host_rss"] = max((rss(p) for p in descendants(me)), default=0)
    restored.stop(now=True)
    async with asyncio.timeout(CHECKPOINT_TIMEOUT):
        await restored.finish()
    shutil.rmtree(root)
    return cell


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, help=OUTPUT_HELP, required=True)
    parser.add_argument(
        "--bytes",
        type=int,
        nargs="+",
        default=[0, 1 << 10, MIB, 16 * MIB, 64 * MIB, 200 * MIB],
    )
    parser.add_argument(
        "--items", type=int, nargs="+", default=[100, 3_000, 30_000, 300_000]
    )
    arguments = parser.parse_args()
    work = new_output(parser, arguments.output)

    cells = []
    for size in arguments.bytes:
        cells.append(asyncio.run(_cell(work, f"b{size}", {"state_bytes": size})))
    for items in arguments.items:
        cells.append(asyncio.run(_cell(work, f"n{items}", {"state_items": items})))
    results = {
        "python": platform.python_version(),
        "machine": platform.platform(),
        "cells": cells,
    }
    (work / "checkpoint-benchmark.json").write_text(
        json.dumps(results, indent=2, sort_keys=True) + "\n"
    )
    print(
        f"{'state':>22} {'ckpt 1 s':>9} {'ckpt 2 s':>9} {'ckpt 3 s':>9} "
        f"{'+store MiB':>10} {'host MiB':>9} {'restore s':>10}"
    )
    for c in cells:
        state = c["state"]
        role = (
            f"{state['state_items']} items"
            if "state_bytes" not in state
            else (
                f"{state['state_bytes'] >> 20} MiB bytes"
                if state["state_bytes"] >= MIB
                else f"{state['state_bytes'] >> 10} KiB bytes"
            )
        )
        k = c["checkpoints"]
        print(
            f"{role:>22} {k[0]['seconds']:9.2f} {k[1]['seconds']:9.2f} "
            f"{k[2]['seconds']:9.2f} {k[2]['store_growth_bytes'] / MIB:10.1f} "
            f"{k[2]['host_rss'] / MIB:9.0f} {c['restore_seconds']:10.2f}"
        )


if __name__ == "__main__":
    main()
