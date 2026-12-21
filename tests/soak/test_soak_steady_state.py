"""A long run of real hosts: memory and throughput stay flat, checkpoints pile up.

Two emitter/sink pairs run for minutes at the top of the design envelope (S7 7.6:
hundreds of commits per second). Every emitter keeps a nested state that it rewrites
in part at every tick, sends 1 KiB messages and, every tenth tick, a 64 KiB object;
both sides record evidence; a checkpoint is taken every few logical seconds. The
controller and every host are sampled while the run proceeds.

Flat means: after a warm-up quarter, the resident memory of the controller and of
each host (the controller includes the store's SQLite cache and the journal) grows
by less than a fixed allowance between the second and the last quarter of the run,
whatever the number of commits; the controller's traced Python memory, which tells
Python retention from native memory and allocator high-water marks, grows by less
than a small allowance in all but one of seven windows after the warm-up (a leak
grows in every window, a one-off such as a table resize in one); the commit rate of the last
quarter is within a factor of the second; and the store grows by the same bytes per
record at the end as at the start.

The workload runs in a fresh interpreter (`tests.support.soak_steady`), so that what
earlier tests left in this process (interned strings, module caches, allocator arenas,
the sizes of global tables) does not move the measurement: alone and in the soak tier
it measures the same thing.

Only samples taken while the attempt ran with every host count: none is taken once
the drive ended, and one taken while hosts were closing is left out. The hosts of
every sample kept are the same processes (the same pids): a host that exited or was
restarted fails the run.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
from pathlib import Path

import pytest

from awere import runs as runs
from tests.support.soak import Sample, journal_counts

pytestmark = pytest.mark.soak

_REPO = Path(__file__).parents[2]
SCALE = float(os.environ.get("AWERE_SOAK_SCALE", "1"))
SECONDS = int(1200 * SCALE)
MIB = 1 << 20
KIB = 1 << 10


def _quarter(samples: list[Sample], index: int) -> list[Sample]:
    size = len(samples) // 4
    return samples[index * size : (index + 1) * size]


def _median(values: list[int] | list[float]) -> float:
    return statistics.median(values)


def _traced_windows(samples: list[Sample], count: int = 7) -> list[float]:
    """The growth of the controller's traced memory from each window to the next:
    the samples after the warm-up quarter cut into `count` equal windows, each
    represented by its median."""
    rest = samples[len(samples) // 4 :]
    size = len(rest) // count
    medians = [
        _median([s.controller_traced for s in rest[i * size : (i + 1) * size]])
        for i in range(count)
    ]
    return [later - earlier for earlier, later in zip(medians, medians[1:])]


def _drive(
    root: Path, out: Path, *extra: str
) -> tuple[str | None, float, list[Sample]]:
    """Drive the workload in a fresh interpreter (`tests.support.soak_steady`), so that
    what earlier tests left in this process does not move the measurement."""
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.support.soak_steady",
            str(root),
            str(SECONDS),
            str(out),
            *extra,
        ],
        cwd=_REPO,
        capture_output=True,
        text=True,
        timeout=4000,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    measured = json.loads(out.read_text())
    samples = [
        Sample(
            seconds=item["seconds"],
            records=item["records"],
            controller_rss=item["controller_rss"],
            host_rss=tuple(item["host_rss"]),
            store_bytes=item["store_bytes"],
            host_pids=tuple(item["host_pids"]),
            controller_traced=item["controller_traced"],
            running=item["running"],
        )
        for item in measured["samples"]
    ]
    return measured["state"], measured["drive_seconds"], samples


def test_a_long_run_keeps_memory_flat_and_throughput_steady(tmp_path: Path) -> None:
    state, drive_seconds, driven = _drive(tmp_path / "run", tmp_path / "samples.json")
    assert state == "succeeded"
    samples = [s for s in driven if s.running]
    assert len(samples) >= 16, "the run is too short to judge"
    pids = {s.host_pids for s in samples}
    assert len(pids) == 1, f"a host came, went or was restarted: {sorted(pids)}"

    second, last = _quarter(samples, 1), _quarter(samples, 3)
    report = [f"{len(samples)} samples over {drive_seconds:.0f} s"]

    controller = _median([s.controller_rss for s in last]) - _median(
        [s.controller_rss for s in second]
    )
    traced = _median([s.controller_traced for s in last]) - _median(
        [s.controller_traced for s in second]
    )
    windows = _traced_windows(samples)
    report.append(
        f"controller growth {controller / MIB:.1f} MiB resident,"
        f" {traced / MIB:.2f} MiB traced (Python); traced growth per window"
        f" {[round(w / KIB) for w in windows]} KiB"
    )
    # Python retention is judged by trend: a leak grows in every window, a one-off
    # (a table that the interpreter resizes, a cache that reaches its bound) in one.
    assert sorted(windows)[1] < 128 * KIB, report
    assert controller < 12 * MIB, report

    for index in range(len(samples[-1].host_rss)):
        growth = _median([s.host_rss[index] for s in last]) - _median(
            [s.host_rss[index] for s in second]
        )
        report.append(f"host {index} growth {growth / MIB:.1f} MiB")
        assert growth < 12 * MIB, report

    def rate(window: list[Sample]) -> float:
        return (window[-1].records - window[0].records) / (
            window[-1].seconds - window[0].seconds
        )

    first_rate, last_rate = rate(second), rate(last)
    report.append(f"records/s {first_rate:.0f} then {last_rate:.0f}")
    assert last_rate > 0.6 * first_rate, report

    def bytes_per_record(window: list[Sample]) -> float:
        return (window[-1].store_bytes - window[0].store_bytes) / (
            window[-1].records - window[0].records
        )

    early, late = bytes_per_record(second), bytes_per_record(last)
    report.append(f"store bytes/record {early:.0f} then {late:.0f}")
    assert late < 1.5 * early, report

    counts = journal_counts(tmp_path / "run")
    assert counts["run.checkpoint_published"] >= SECONDS // 5 - 2
    with runs.open_run(tmp_path / "run") as history:
        assert len(history.checkpoints()) >= SECONDS // 5 - 2
    print("; ".join(report))
