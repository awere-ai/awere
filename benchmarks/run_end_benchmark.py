"""Cost of the run-end term X (S4 4.12.2) on star topologies.

Run from the repository root in the development environment::

    uv run python -m benchmarks.run_end_benchmark --output /path/to/work \\
        --baseline-src /path/to/older/tree/src

Each cell is one real run in its own process: a run-ending `world` (lookahead 0,
or 1/100 with ``--world-lookahead``) ticks ten times per logical second and
observes ``N`` agents, each answering with an action after 1/100 s
(``--sleep-ms`` of wall time per agent call and emitter tick mimics a model's
latency);
``--independent`` adds that many emitter/sink pairs that never talk to the
world. The world ends the run at its last tick.

Variants: ``a`` is the tree under ``--baseline-src`` (put first on the module
path), ``b`` this tree. They run interleaved (a, b, a, b, ...) for ``--rounds``
rounds per instance count.

A cell measures the scheduler (wall seconds inside the outermost calls of
public `Scheduler` methods), the calls T (commit records), the drive's wall
time, the controller's CPU time during the drive and the hosts' CPU time. The
machine is shared: before a cell the 1-minute load average must be below
``--max-load`` (it waits up to ``--settle`` seconds), and a cell during which
other processes used more than ``--max-other`` cores (from /proc/stat, less this
cell's own processes) is discarded and repeated (at most ``--retries`` times).

Results are printed and written as ``run-end-benchmark.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from awere import runs
from awere.attempt.records import COMMIT
from awere.schedule.engine import Scheduler
from benchmarks._work import OUTPUT_HELP, REPOSITORY, new_output, variant_environment
from tests.support.soak import ROOT, journal_counts, pool


def _spec(cell: dict[str, Any]) -> dict[str, Any]:
    local = {"launcher": "local"}
    seconds = cell["seconds"]
    instances: dict[str, Any] = {
        "world": {
            "component": "world_la" if cell["world_lookahead"] else "world",
            "config": {"period": "1/10", "end_at": 10 * seconds},
            "launch": local,
            "run_ending": True,
        }
    }
    connections: list[dict[str, str]] = []
    for i in range(cell["agents"]):
        instances[f"a{i}"] = {
            "component": "agent",
            "config": {"sleep_ms": cell["sleep_ms"]},
            "launch": local,
        }
        connections.append({"from": "world.obs", "to": f"a{i}.obs"})
        connections.append({"from": f"a{i}.act", "to": "world.act"})
    for i in range(cell["independent"]):
        instances[f"e{i}"] = {
            "component": "emitter",
            "config": {"period": "1/10", "sleep_ms": cell["sleep_ms"]},
            "launch": local,
        }
        instances[f"s{i}"] = {"component": "sink", "config": {}, "launch": local}
        connections.append({"from": f"e{i}.out", "to": f"s{i}.in"})
        connections.append({"from": f"s{i}.ack", "to": f"e{i}.in"})
    names = ("world", "world_la", "agent", "emitter", "sink")
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {name: {"path": name} for name in names},
        "instances": instances,
        "connections": connections,
        "options": {"isolation": "debug", "end": {"logical_end": str(seconds + 1)}},
        "engineering": {"workers": cell["workers"]},
    }


class _Timer:
    """Wall seconds inside the outermost calls of public `Scheduler` methods."""

    def __init__(self) -> None:
        self.seconds = 0.0
        self.depth = 0

    def install(self) -> None:
        for name, value in list(vars(Scheduler).items()):
            if name.startswith("_") or not callable(value):
                continue
            setattr(Scheduler, name, self._wrap(value))

    def _wrap(self, method: Any) -> Any:
        @functools.wraps(method)
        def timed(*args: Any, **kwargs: Any) -> Any:
            if self.depth:
                return method(*args, **kwargs)
            self.depth += 1
            began = time.perf_counter()
            try:
                return method(*args, **kwargs)
            finally:
                self.seconds += time.perf_counter() - began
                self.depth -= 1

        return timed


def _busy_seconds() -> float:
    """CPU seconds the whole machine has been busy (/proc/stat)."""
    with open("/proc/stat") as stat:
        fields = [int(x) for x in stat.readline().split()[1:]]
    user, nice, system, _idle, _iowait, irq, softirq, steal = fields[:8]
    return (user + nice + system + irq + softirq + steal) / os.sysconf("SC_CLK_TCK")


async def _drive(
    document: dict[str, Any], root: Path, components: Path
) -> dict[str, Any]:
    live = await runs.start(document, root, pool=components, base=ROOT, seed=1)
    controller = live._local.controller
    began, cpu = time.perf_counter(), time.process_time()
    await live.drive()
    drive_seconds = time.perf_counter() - began
    controller_cpu = time.process_time() - cpu
    end = controller.scheduler.end
    result = await live.finish()
    if result.state != "succeeded":
        raise RuntimeError(f"the run-end workload did not succeed: {result}")
    after_end = getattr(end, "after_run_end", None)
    if after_end is None:
        after_end = end.after_end
    return {
        "drive_seconds": drive_seconds,
        "controller_cpu_seconds": controller_cpu,
        "end": end.ends[0].condition,
        "ran_past": len(end.ran_past),
        "after_run_end": len(after_end),
    }


def run_cell(cell: dict[str, Any]) -> dict[str, Any]:
    """One run in this process; `cell` names the variant and the topology."""
    components = pool()
    timer = _Timer()
    timer.install()
    root = Path(cell["root"])
    load_before = os.getloadavg()[0]
    busy, own, began = _busy_seconds(), os.times(), time.perf_counter()
    result = asyncio.run(_drive(_spec(cell), root, components))
    wall = time.perf_counter() - began
    after = os.times()
    busy = _busy_seconds() - busy
    mine = (after.user - own.user) + (after.system - own.system)
    hosts = (after.children_user - own.children_user) + (
        after.children_system - own.children_system
    )
    commits = journal_counts(root)[COMMIT]
    shutil.rmtree(root)
    return {
        **cell,
        **result,
        "commits": commits,
        "scheduler_seconds": timer.seconds,
        "scheduler_ms_per_commit": 1000 * timer.seconds / commits,
        "commits_per_second": commits / result["drive_seconds"],
        "hosts_cpu_seconds": hosts,
        "load_before": load_before,
        "load_after": os.getloadavg()[0],
        "other_cores": max(0.0, (busy - mine - hosts) / wall),
    }


def _measure(
    cell: dict[str, Any], baseline: Path | None, arguments: argparse.Namespace
) -> dict[str, Any]:
    environment = variant_environment(cell["variant"], baseline)
    discarded: list[dict[str, Any]] = []
    for _ in range(arguments.retries + 1):
        waited = time.monotonic()
        while (
            os.getloadavg()[0] >= arguments.max_load
            and time.monotonic() - waited < arguments.settle
        ):
            time.sleep(5)
        child = subprocess.run(
            [
                sys.executable,
                "-m",
                "benchmarks.run_end_benchmark",
                "--cell",
                json.dumps(cell),
            ],
            cwd=REPOSITORY,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        if child.returncode:
            raise SystemExit(
                f"The benchmark subprocess failed.\n{child.stderr or child.stdout}"
            )
        result = json.loads(child.stdout.splitlines()[-1])
        if (
            result["load_before"] < arguments.max_load
            and result["other_cores"] <= arguments.max_other
        ):
            result["discarded"] = discarded
            return result
        discarded.append(
            {k: result[k] for k in ("load_before", "load_after", "other_cores")}
        )
    raise SystemExit(
        f"No eligible sample for {cell['agents']} agents, variant {cell['variant']}, "
        f"round {cell['round'] + 1}. Rejected load measurements: {discarded}"
    )


def _summary(values: list[float]) -> str:
    return f"{statistics.median(values):.3f} [{min(values):.3f}-{max(values):.3f}]"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cell", help=argparse.SUPPRESS)
    parser.add_argument("--output", type=Path, help=OUTPUT_HELP)
    parser.add_argument("--baseline-src", type=Path)
    parser.add_argument("--agents", type=int, nargs="+", default=[4, 8, 16, 32, 64])
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--world-lookahead", action="store_true")
    parser.add_argument("--independent", type=int, default=0)
    parser.add_argument(
        "--independent-per-agent",
        type=float,
        default=None,
        help="independent pairs per agent (overrides --independent)",
    )
    parser.add_argument("--sleep-ms", type=int, default=0)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--variants", nargs="+", choices=("a", "b"))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--max-load", type=float, default=2.0)
    parser.add_argument("--max-other", type=float, default=1.0)
    parser.add_argument("--settle", type=float, default=600.0)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--role", default="")
    arguments = parser.parse_args()
    if arguments.cell is not None:
        print(json.dumps(run_cell(json.loads(arguments.cell))))
        return
    if arguments.output is None:
        parser.error("--output is required")
    if arguments.variants is None:
        arguments.variants = ["a", "b"] if arguments.baseline_src else ["b"]
    elif "a" in arguments.variants and arguments.baseline_src is None:
        parser.error("variant a needs --baseline-src")
    if Path(arguments.role).name != arguments.role and arguments.role:
        parser.error("--role must be a name without directory separators")
    if arguments.rounds < 1 or arguments.retries < 0:
        parser.error("--rounds must be positive and --retries must be nonnegative")
    work = new_output(parser, arguments.output)
    cells: list[dict[str, Any]] = []
    for agents in arguments.agents:
        independent = arguments.independent
        if arguments.independent_per_agent is not None:
            independent = int(agents * arguments.independent_per_agent)
        for round_ in range(arguments.rounds):
            for variant in arguments.variants:
                cell = {
                    "role": arguments.role,
                    "variant": variant,
                    "round": round_,
                    "agents": agents,
                    "independent": independent,
                    "world_lookahead": arguments.world_lookahead,
                    "sleep_ms": arguments.sleep_ms,
                    "workers": arguments.workers,
                    "seconds": arguments.seconds,
                    "root": str(work / f"run-{arguments.role}-{agents}-{variant}"),
                }
                result = _measure(cell, arguments.baseline_src, arguments)
                cells.append(result)
                print(
                    f"{arguments.role} N={agents} {variant} r{round_}"
                    f" T={result['commits']} sched"
                    f" {result['scheduler_ms_per_commit']:.3f} ms/commit"
                    f" {result['commits_per_second']:.0f}/s wall"
                    f" {result['drive_seconds']:.2f} s ctl"
                    f" {result['controller_cpu_seconds']:.2f} s hosts"
                    f" {result['hosts_cpu_seconds']:.2f} s load"
                    f" {result['load_before']:.2f} other {result['other_cores']:.2f}"
                    f" past {result['ran_past']}/{result['after_run_end']}"
                    f" discarded {len(result['discarded'])}",
                    flush=True,
                )
        for variant in arguments.variants:
            mine = [
                c for c in cells if c["agents"] == agents and c["variant"] == variant
            ]
            print(
                f"  {arguments.role} N={agents} {variant}: T"
                f" {_summary([c['commits'] for c in mine])}, sched ms/commit"
                f" {_summary([c['scheduler_ms_per_commit'] for c in mine])}, commits/s"
                f" {_summary([c['commits_per_second'] for c in mine])}, wall s"
                f" {_summary([c['drive_seconds'] for c in mine])}",
                flush=True,
            )
    results = {
        "python": platform.python_version(),
        "machine": platform.platform(),
        "conditions": {
            "max_load": arguments.max_load,
            "max_other_cores": arguments.max_other,
            "rounds": arguments.rounds,
        },
        "cells": cells,
    }
    name = f"run-end-benchmark{'-' + arguments.role if arguments.role else ''}.json"
    (work / name).write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
