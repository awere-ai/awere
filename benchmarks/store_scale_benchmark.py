"""Export, archive verification, history reading and gc against store size.

Run from the repository root in the development environment::

    uv run python -m benchmarks.store_scale_benchmark --output /path/to/work

Two kinds of working store are built by real runs of ``tests/support/soak_components``
(one emitter/sink pair, scheduled checkpoints, evidence on every tick):

* ``objects``: the emitter also sends an object of ``--object-mib`` MiB per tick, so
  the store is dominated by object bytes (``--object-gib`` lists the target sizes);
* ``records``: small messages, so the store is dominated by journal records
  (``--ticks`` lists the run lengths; a tick is three commits and one evidence record).

For each store, in a fresh subprocess each (so that peak memory is its own): ``gc``
(report only), ``export`` to an archive, ``open_evidence`` of the archive (which
verifies it completely), ``open_run`` and ``trajectory()`` of the working store and of
the archive, and the same two read by the iterators (``iter_records``, ``iter_evidence``
and the batches and outputs of ``iter_trajectory``). Each reports wall seconds and the
peak resident memory above the start.
A store is removed after its measurements.

Results are printed and written as ``store-scale-benchmark.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from benchmarks._work import OUTPUT_HELP, new_output
from tests.support.soak import drive_sampled, journal_counts, spec, tree_size

MIB = 1 << 20
GIB = 1 << 30


def _status(field: str) -> int:
    """A size in bytes from /proc/self/status."""
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1]) * 1024
    raise KeyError(field)


def _child(operation: str, source: str, target: str) -> None:
    """One measured operation (runs in the subprocess)."""
    from awere import runs
    from awere.evidence import open_evidence

    # A forked child inherits its parent's peak; reset the high-water mark first.
    Path("/proc/self/clear_refs").write_text("5")
    start = _status("VmRSS")
    detail: dict[str, Any] = {}
    began = time.perf_counter()
    if operation == "gc":
        report = runs.gc(source)
        detail["garbage_objects"] = report.objects
    elif operation == "export":
        runs.export(source, target)
    elif operation == "verify":
        with open_evidence(Path(source)) as evidence:
            detail["objects"] = sum(1 for _ in evidence.objects())
    elif operation == "open_run":
        with runs.open_run(source) as history:
            opened = time.perf_counter()
            trajectory = history.trajectory()
            detail["open_seconds"] = opened - began
            detail["trajectory_seconds"] = time.perf_counter() - opened
            detail["batches"] = len(trajectory.batches)
            detail["checkpoints"] = len(history.checkpoints())
    elif operation == "stream":
        with runs.open_run(source) as history:
            opened = time.perf_counter()
            detail["open_seconds"] = opened - began
            records = 0
            for attempt in history.attempts():
                records += sum(1 for _ in history.iter_records(attempt))
            detail["records"] = records
            detail["evidence"] = sum(1 for _ in history.iter_evidence())
            detail["batches"] = sum(1 for _ in history.iter_trajectory("batches"))
            detail["outputs"] = sum(1 for _ in history.iter_trajectory("outputs"))
            detail["trajectory_seconds"] = time.perf_counter() - opened
    else:
        raise SystemExit(f"unknown operation {operation}")
    seconds = time.perf_counter() - began
    peak = _status("VmHWM")
    print(
        json.dumps(
            {
                "seconds": seconds,
                "peak_rss_growth_bytes": peak - start,
                **detail,
            }
        )
    )


def _measure(
    operation: str, source: Path, target: Path | None = None
) -> dict[str, Any]:
    done = subprocess.run(
        (
            sys.executable,
            "-m",
            "benchmarks.store_scale_benchmark",
            "--child",
            operation,
            os.fspath(source),
            "" if target is None else os.fspath(target),
        ),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout.splitlines()[-1])


def measure_archive(archive: Path) -> dict[str, Any]:
    """Verify an archive in a fresh process and measure its peak memory growth."""
    return {**_measure("verify", archive), "archive_bytes": archive.stat().st_size}


def _build(work: Path, name: str, seconds: int, **emitter: Any) -> dict[str, Any]:
    root = work / name
    checkpoints = tuple(str(seconds * i // 8) for i in range(1, 8))
    document = spec(
        end=seconds,
        checkpoints=checkpoints,
        evidence=True,
        sink_evidence=True,
        **emitter,
    )
    started = time.perf_counter()
    driven = asyncio.run(drive_sampled(document, root, interval=30.0, store_size=False))
    assert driven.result is not None and driven.result.state == "succeeded"
    counts = journal_counts(root)
    return {
        "root": root,
        "build_seconds": time.perf_counter() - started,
        "records": sum(counts.values()),
        "store_bytes": tree_size(root),
    }


def _scale(work: Path, name: str, seconds: int, **emitter: Any) -> dict[str, Any]:
    built = _build(work, name, seconds, **emitter)
    root = built.pop("root")
    archive = work / f"{name}.zip"
    cell: dict[str, Any] = {"name": name, **built}
    cell["gc"] = _measure("gc", root)
    cell["export"] = _measure("export", root, archive)
    verified = measure_archive(archive)
    cell["archive_bytes"] = verified.pop("archive_bytes")
    cell["verify"] = verified
    cell["open_store"] = _measure("open_run", root)
    cell["open_archive"] = _measure("open_run", archive)
    cell["stream_store"] = _measure("stream", root)
    cell["stream_archive"] = _measure("stream", archive)
    shutil.rmtree(root)
    archive.unlink()
    return cell


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        _child(*sys.argv[2:5])
        return
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, help=OUTPUT_HELP, required=True)
    parser.add_argument("--object-gib", type=float, nargs="*", default=[0.25, 1.0, 3.0])
    parser.add_argument("--object-mib", type=int, default=4)
    parser.add_argument("--ticks", type=int, nargs="*", default=[10000, 30000, 100000])
    arguments = parser.parse_args()
    work = new_output(parser, arguments.output)

    cells = []
    for gib in arguments.object_gib:
        ticks = int(gib * GIB / (arguments.object_mib * MIB))
        cells.append(
            _scale(
                work,
                f"objects-{gib}",
                max(ticks // 10, 8),
                blob_bytes=arguments.object_mib * MIB,
            )
        )
    for ticks in arguments.ticks:
        cells.append(_scale(work, f"records-{ticks}", ticks // 10))
    results = {
        "python": platform.python_version(),
        "machine": platform.platform(),
        "cells": cells,
    }
    (work / "store-scale-benchmark.json").write_text(
        json.dumps(results, indent=2, sort_keys=True) + "\n"
    )
    print(
        f"{'run_directory':>16} {'records':>8} {'store MiB':>9} {'arch MiB':>8} {'gc s':>6} "
        f"{'export s':>8} {'verify s':>8} {'open s':>7} {'traj s':>7} {'a.open s':>8} {'a.traj s':>8} "
        f"{'held MiB':>8} {'stream s':>8} {'stream MiB':>10}"
    )
    for c in cells:
        print(
            f"{c['name']:>16} {c['records']:8d} {c['store_bytes'] / MIB:9.0f} "
            f"{c['archive_bytes'] / MIB:8.0f} {c['gc']['seconds']:6.1f} "
            f"{c['export']['seconds']:8.1f} {c['verify']['seconds']:8.1f} "
            f"{c['open_store']['open_seconds']:7.1f} {c['open_store']['trajectory_seconds']:7.1f} "
            f"{c['open_archive']['open_seconds']:8.1f} {c['open_archive']['trajectory_seconds']:8.1f} "
            f"{c['open_store']['peak_rss_growth_bytes'] / MIB:8.0f} "
            f"{c['stream_store']['seconds']:8.1f} "
            f"{c['stream_store']['peak_rss_growth_bytes'] / MIB:10.0f}"
        )


if __name__ == "__main__":
    main()
