"""Archive verification benchmark: time and memory of ``open_evidence`` on an archive.

Run from the repository root in the development environment::

    uv run python -m benchmarks.export_verify_benchmark --output /tmp/verify-bench

Two archives are built from contract 1.0 runs and each is opened in a fresh
subprocess:

* ``checkpoints``: a paused harness run with ``--checkpoints`` on-demand checkpoints,
  each of whose snapshots holds two binary entries and shares most
  of its entries with the previous checkpoint, so the time to verify is
  dominated by reading those entries. Verification reads each owned object once;
* ``objects``: ``--objects`` random objects of ``--object-mib`` MiB each owned
  by evidence records, an archive many times larger than the memory a reader
  may add. The subprocess reports its peak resident memory above its
  start.

Results are printed and written as ``archive-verify-benchmark.json``.
"""

from __future__ import annotations

import argparse
import json
import platform
import time
from pathlib import Path
from typing import Any

from awere.export.construction import create_run_export
from benchmarks._work import OUTPUT_HELP, new_output
from benchmarks.store_scale_benchmark import measure_archive
from tests.support.run_fixture import many_checkpoints, paged_run


def _checkpoints(work: Path, checkpoints: int) -> Path:
    fixture = many_checkpoints(work / "run-c", "bench", count=checkpoints)
    archive = work / "checkpoints.zip"
    create_run_export(fixture.store, archive)
    return archive


def _objects(work: Path, count: int, mebibytes: int) -> Path:
    fixture = paged_run(
        work / "run-o", "objects", evidence=count, object_bytes=mebibytes << 20
    )
    archive = work / "objects.zip"
    create_run_export(fixture.store, archive)
    return archive


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, help=OUTPUT_HELP, required=True)
    parser.add_argument("--checkpoints", type=int, default=200)
    parser.add_argument("--objects", type=int, default=32)
    parser.add_argument("--object-mib", type=int, default=16)
    arguments = parser.parse_args()
    work = new_output(parser, arguments.output)

    results: dict[str, Any] = {"python": platform.python_version()}
    started = time.perf_counter()
    wide = _checkpoints(work, arguments.checkpoints)
    results["build_checkpoints_seconds"] = time.perf_counter() - started
    results["checkpoints"] = measure_archive(wide)
    large = _objects(work, arguments.objects, arguments.object_mib)
    results["objects"] = measure_archive(large)
    (work / "archive-verify-benchmark.json").write_text(
        json.dumps(results, indent=2, sort_keys=True) + "\n"
    )
    for role in ("checkpoints", "objects"):
        value = results[role]
        print(
            f"{role:>21}: {value['archive_bytes'] / 2**20:8.1f} MiB archive, "
            f"{value['objects']:6d} objects, {value['seconds']:7.2f} s, "
            f"peak resident growth {value['peak_rss_growth_bytes'] / 2**20:6.1f} MiB"
        )


if __name__ == "__main__":
    main()
