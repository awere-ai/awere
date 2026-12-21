"""Spec builders and process measurements for the soak tier and the benchmarks.

The components are in `soak_components`: `emitter` ticks and sends a message (and
optionally an object) on every tick, keeping state of a configurable size; `sink`
counts what it receives. A run has `pairs` emitter/sink pairs.
"""

from __future__ import annotations

import asyncio
import gc
import os
import time
import tracemalloc
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

from awere import runs as runs
from awere.attempt.store import RunStore
from awere.base.experiment_layout import STORE
from tests.support.packing import packed

ROOT = packed(Path(__file__).resolve().parent / "soak_components")


_POOLS: list[Path] = []


def pool() -> Path:
    """A component pool shared by the soak runs of this process: run specs name the
    packages below `ROOT` by path, and restore and derive find them here. Its schema
    pool beside it holds the soak components' schema packages."""
    if not _POOLS:
        import atexit
        import shutil
        import tempfile

        from tests.support.schema_packages import pool_from_packages

        found = Path(tempfile.mkdtemp(prefix="awere-soak-pool-"))
        atexit.register(shutil.rmtree, found, True)
        pool_from_packages(found / "schemas", (ROOT / "schemas", ROOT / "blob-schemas"))
        _POOLS.append(found / "components")
    return _POOLS[0]


def spec(
    *,
    end: int | str,
    pairs: int = 1,
    checkpoints: tuple[Any, ...] = (),
    period: str = "1/10",
    sink_evidence: bool = False,
    closed: bool = True,
    linked: bool = False,
    only: dict[str, dict[str, Any]] | None = None,
    **emitter: Any,
) -> dict[str, Any]:
    """`pairs` emitters, each wired to its own sink, ticking every `period` seconds.

    `emitter` is the emitters' config (see `emitter.py`); the run ends at logical
    second `end`. `only` adds config to single emitters by instance name. A `closed` pair has the sink acknowledge every message, so that the
    emitter cannot run ahead of it; `linked` also sends every acknowledgement to the
    next pair's emitter, so that the whole graph is one strongly connected component
    (otherwise the pairs are independent); an open pair is a one-way stream, whose sink may
    queue the whole run.
    """
    names = [f"e{i}" for i in range(pairs)]
    instances: dict[str, Any] = {}
    connections: list[dict[str, str]] = []
    for i, name in enumerate(names):
        instances[name] = {
            "component": "emitter",
            "config": {"period": period, **emitter, **(only or {}).get(name, {})},
            "launch": {"launcher": "local"},
        }
        instances[f"s{i}"] = {
            "component": "sink",
            "config": {"evidence": sink_evidence, "ack": closed},
            "launch": {"launcher": "local"},
        }
        connections.append({"from": f"{name}.out", "to": f"s{i}.in"})
        if closed:
            connections.append({"from": f"s{i}.ack", "to": f"{name}.in"})
            if linked and pairs > 1:
                # The acknowledgement also reaches the next emitter: one connected graph.
                following = f"e{(i + 1) % pairs}"
                connections.append({"from": f"s{i}.ack", "to": f"{following}.in"})
        if "blob_bytes" in emitter:
            connections.append({"from": f"{name}.blob", "to": f"s{i}.blob"})
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"emitter": {"path": "emitter"}, "sink": {"path": "sink"}},
        "instances": instances,
        "connections": connections,
        "options": {
            "isolation": "debug",
            "end": {"logical_end": str(end)},
            "checkpoints": [str(c) for c in checkpoints],
        },
    }


def every(step: Fraction | int | str, end: int) -> tuple[str, ...]:
    """Checkpoint times `step, 2*step, ...` below `end` (logical seconds)."""
    step = Fraction(step)
    count = int((end - 1) / step)
    return tuple(str(step * i) for i in range(1, count + 1))


# Process measurements (Linux /proc) ------------------------------------------------------


def rss(pid: int) -> int:
    """Resident set size of a process in bytes (0 when it is gone)."""
    try:
        with open(f"/proc/{pid}/statm") as statm:
            return int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except OSError:
        return 0


def descendants(pid: int) -> list[int]:
    """The live descendant processes of `pid` (hosts and their children)."""
    parents: dict[int, int] = {}
    for entry in os.scandir("/proc"):
        if entry.name.isdigit():
            try:
                with open(f"/proc/{entry.name}/stat") as stat:
                    fields = stat.read().rsplit(")", 1)[1].split()
                parents[int(entry.name)] = int(fields[1])
            except (OSError, IndexError, ValueError):
                continue
    found: list[int] = []
    frontier = [pid]
    while frontier:
        parent = frontier.pop()
        for child, owner in parents.items():
            if owner == parent:
                found.append(child)
                frontier.append(child)
    return found


def tree_size(path: Path) -> int:
    """Bytes of the files under `path`."""
    total = 0
    for entry in walk(path):
        total += entry.stat(follow_symlinks=False).st_size
    return total


def walk(path: Path) -> Iterator[os.DirEntry[str]]:
    for entry in os.scandir(path):
        if entry.is_dir(follow_symlinks=False):
            yield from walk(Path(entry.path))
        elif entry.is_file(follow_symlinks=False):
            yield entry


def journal_counts(run_dir: Path) -> Counter[str]:
    """The records of every attempt of a finished run, counted by type."""
    counts: Counter[str] = Counter()
    with RunStore(run_dir / STORE, read_only=True) as store:
        for attempt, _ in store.attempts():
            for _, record in store.iterate(attempt):
                counts[record.record_type] += 1
    return counts


# A sampled run ---------------------------------------------------------------------------


@dataclass
class Sample:
    """The state of a running attempt at one moment."""

    seconds: float
    """Wall seconds since the drive began."""
    records: int
    """Journal records of the attempt so far."""
    controller_rss: int
    host_rss: tuple[int, ...]
    """Resident bytes of each host process (and its children), by pid order."""
    store_bytes: int
    host_pids: tuple[int, ...] = ()
    """The pids of `host_rss`, in the same order."""
    controller_traced: int = 0
    """Bytes of the controller's Python objects that tracemalloc traces, after a
    collection (0 unless the drive traces)."""
    running: bool = True
    """Whether the attempt was running with every host when the sample was taken (not
    yet ending, closing hosts or ended)."""


@dataclass
class Driven:
    """A run driven to its end, with the samples taken on the way."""

    result: runs.RunResult | None = None
    samples: list[Sample] = field(default_factory=list)
    start_seconds: float = 0.0
    drive_seconds: float = 0.0
    finish_seconds: float = 0.0


async def drive_sampled(
    spec_document: dict[str, Any],
    run_dir: Path,
    *,
    interval: float = 5.0,
    seed: int = 1,
    store_size: bool = True,
    each_sample: Callable[[Sample, runs.Run], object] | None = None,
    timeout: float | None = None,
    trace: bool = False,
) -> Driven:
    """Start a run, drive it to its end and sample memory, records and store size.

    The sampler runs in the controller's loop between its awaits, so a sample is a
    fair view of the process the experiment pays for. No sample is taken once the
    drive has ended. With `trace`, tracemalloc runs during the drive and each sample
    also holds the controller's traced Python memory, so that Python retention can be
    told from native memory and allocator high-water marks in the resident size.
    """
    started = time.perf_counter()
    live = await runs.start(spec_document, run_dir, pool=pool(), base=ROOT, seed=seed)
    driven = Driven()
    driven.start_seconds = time.perf_counter() - started
    controller = live._local.controller
    task = asyncio.create_task(live.drive())
    began = time.perf_counter()
    me = os.getpid()
    if trace:
        tracemalloc.start()
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=interval)
            if done:
                break  # the drive ended: hosts are gone or going
            running = controller.state.value == "running" and all(
                slot.host is not None for slot in controller.slots.values()
            )
            traced = 0
            if trace:
                gc.collect()
                traced = tracemalloc.get_traced_memory()[0]
            pids = tuple(sorted(descendants(me)))
            sample = Sample(
                time.perf_counter() - began,
                controller.store.last_sequence(controller.attempt_id),
                rss(me),
                tuple(rss(pid) for pid in pids),
                tree_size(run_dir / STORE) if store_size else 0,
                pids,
                traced,
                running,
            )
            driven.samples.append(sample)
            if each_sample is not None:
                each_sample(sample, live)
            if timeout is not None and sample.seconds > timeout:
                live.stop(now=True)
                break
        await task
    finally:
        driven.drive_seconds = time.perf_counter() - began
        if trace:
            tracemalloc.stop()
    finishing = time.perf_counter()
    driven.result = await live.finish()
    driven.finish_seconds = time.perf_counter() - finishing
    return driven
