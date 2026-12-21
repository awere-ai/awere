"""Commit throughput of real runs: records per second against message size and instances.

Run from the repository root in the development environment::

    uv run python -m benchmarks.commit_throughput_benchmark --output /path/to/work

Each cell is one run of ``--pairs`` emitter/sink pairs (the components of
``tests/support/soak_components``): every emitter sends a message of ``--sizes``
bytes ten times per logical second and the sink acknowledges it, so a tick costs
three committed calls. A size of 1 MiB or more is sent as an object (the protocol
frame is 1 MiB), the others inline in the message. The run is driven to its end
without pacing; the figures are the journal's commit records per wall second of
the drive (hosts are already started and the trajectory is not yet read), the
journal and store bytes per commit, and the peak resident memory of the
controller and of one host.

Results are printed and written as ``commit-throughput-benchmark.json``.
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

from awere.attempt.records import COMMIT
from benchmarks._work import OUTPUT_HELP, new_output
from tests.support.soak import drive_sampled, journal_counts, spec, tree_size

MIB = 1 << 20


def _cell(
    work: Path,
    pairs: int,
    size: int,
    seconds: int,
    name: str,
    *,
    closed: bool = True,
    evidence: bool = False,
    linked: bool = False,
) -> dict[str, Any]:
    root = work / name
    options: dict[str, Any] = {"blob_bytes": size} if size >= MIB else {"payload": size}
    document = spec(
        end=seconds,
        pairs=pairs,
        closed=closed,
        linked=linked,
        evidence=evidence,
        sink_evidence=evidence,
        **options,
    )
    driven = asyncio.run(drive_sampled(document, root, interval=1.0, store_size=False))
    assert driven.result is not None and driven.result.state == "succeeded"
    counts = journal_counts(root)
    commits = counts[COMMIT]
    store = tree_size(root)
    cell = {
        "pairs": pairs,
        "closed": closed,
        "linked": linked,
        "evidence": evidence,
        "evidence_records": counts["run.evidence"],
        "instances": 2 * pairs,
        "message_bytes": size,
        "logical_seconds": seconds,
        "commits": commits,
        "records": sum(counts.values()),
        "drive_seconds": driven.drive_seconds,
        "finish_seconds": driven.finish_seconds,
        "commits_per_second": commits / driven.drive_seconds,
        "store_bytes": store,
        "store_bytes_per_commit": store / commits,
        "peak_controller_rss": max(s.controller_rss for s in driven.samples),
        "peak_host_rss": max(
            (max(s.host_rss, default=0) for s in driven.samples), default=0
        ),
    }
    shutil.rmtree(root)
    return cell


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, help=OUTPUT_HELP, required=True)
    parser.add_argument("--pairs", type=int, nargs="+", default=[1, 2, 4, 8, 16, 32])
    parser.add_argument(
        "--sizes", type=int, nargs="+", default=[0, 1024, 16384, 262144, MIB, 8 * MIB]
    )
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument(
        "--sweep",
        choices=("both", "size", "instances", "open", "evidence", "linked"),
        default="both",
        help="size: one pair across sizes; instances: 1 KiB across pairs; linked: pairs whose acknowledgements also reach the next emitter (one"
        " connected graph); evidence: one pair"
        " with an evidence record from the emitter and the sink at every tick; open: one-way"
        " streams (the sink does not acknowledge, so it may queue the whole run) of"
        " --open-seconds logical seconds, with 4 pairs",
    )
    parser.add_argument("--open-seconds", type=int, nargs="+", default=[10, 20, 40, 80])
    arguments = parser.parse_args()
    work = new_output(parser, arguments.output)

    cells = []
    started = time.perf_counter()
    if arguments.sweep in ("both", "instances"):
        for pairs in arguments.pairs:
            cells.append(_cell(work, pairs, 1024, arguments.seconds, f"i{pairs}"))
    if arguments.sweep in ("both", "size"):
        for size in arguments.sizes:
            cells.append(_cell(work, 1, size, arguments.seconds, f"s{size}"))
    if arguments.sweep == "linked":
        for pairs in arguments.pairs:
            cells.append(
                _cell(work, pairs, 1024, arguments.seconds, f"l{pairs}", linked=True)
            )
    if arguments.sweep == "evidence":
        for pairs in arguments.pairs:
            cells.append(
                _cell(work, pairs, 1024, arguments.seconds, f"v{pairs}", evidence=True)
            )
    if arguments.sweep == "open":
        for seconds in arguments.open_seconds:
            cells.append(_cell(work, 4, 1024, seconds, f"o{seconds}", closed=False))
    results = {
        "python": platform.python_version(),
        "machine": platform.platform(),
        "total_seconds": time.perf_counter() - started,
        "cells": cells,
    }
    (work / "commit-throughput-benchmark.json").write_text(
        json.dumps(results, indent=2, sort_keys=True) + "\n"
    )
    print(
        f"{'closed':>6} {'evid':>5} {'instances':>9} {'message':>10} {'commits':>8} {'commits/s':>10} "
        f"{'B/commit':>9} {'ctrl MiB':>9} {'host MiB':>9}"
    )
    for c in cells:
        print(
            f"{c['closed']!s:>6} {c['evidence_records']:5d} {c['instances']:9d} {c['message_bytes']:10d} {c['commits']:8d} "
            f"{c['commits_per_second']:10.0f} {c['store_bytes_per_commit']:9.0f} "
            f"{c['peak_controller_rss'] / MIB:9.0f} {c['peak_host_rss'] / MIB:9.0f}"
        )


if __name__ == "__main__":
    main()
