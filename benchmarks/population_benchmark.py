"""What the run controller costs per World tick with a population of request-reply members.

Run from the repository root in the development environment::

    uv run python -m benchmarks.population_benchmark --output /path/to/work \\
        --baseline-src /path/to/older/tree/src --members 10 50 100

The workload measures a request-and-reply population. One run-ending World (`tests/support/soak_components/popworld`) adds ``N`` members of the
template `agents` (`popmember`) at its first tick, or has them as static instances with
``--static``; at every logical second each member asks the World with a request of
``--asking`` characters and the World replies with ``--payload`` characters, so a tick
is two commits per member and one or two of the World's. The World records evidence at
every tick, and checkpoints are taken at the last ``--restore-ticks`` ticks' start.

For each ``N`` and variant (``a`` the tree under ``--baseline-src``, put first on the
module path; ``b`` this tree), each in a new process:

* ``tick``: CPU seconds of the controller process per World tick, from two runs of
  ``--ticks`` and ``3 * --ticks`` ticks (the difference over the ticks between them, so
  host start and the end of the run cancel);
* ``restore``: CPU seconds per tick of a restore from the checkpoint ``--restore-ticks``
  before the end of the longer run, driven to its end;
* ``bytes``: journal bytes per commit of the longer run.

The variants run interleaved for ``--rounds`` rounds (medians are reported), each
cell under ``taskset -c`` with ``--cpus`` (a machine with performance and efficiency
cores gives CPU times of one process that differ by a factor of two otherwise). Every
run must give the same trajectory and journal bytes per commit; a difference fails the
benchmark. Results are printed and written as ``population-benchmark.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import platform
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from benchmarks._work import OUTPUT_HELP, REPOSITORY, new_output, variant_environment

RUN_ID = re.compile(rb"\d{8}T\d{6}-[a-z0-9]{8}")


def spec(
    members: int,
    ticks: int,
    *,
    static: bool,
    payload: int,
    asking: int,
    checkpoints: tuple[int, ...] = (),
) -> dict[str, Any]:
    """The run spec: a World and `members` members, static or a population."""
    local = {"launcher": "local"}
    world = {
        "component": "popworld",
        "config": {
            "period": "1",
            "end_at": ticks,
            "payload": payload,
            "state_bytes": asking,
            "evidence": True,
            "state_items": 0 if static else members,
            "blob_every": 0,
        },
        "launch": local,
        "run_ending": True,
    }
    document: dict[str, Any] = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {
            "popworld": {"path": "popworld"},
            "popmember": {"path": "popmember"},
        },
        "instances": {"world": world},
        "connections": [],
        "options": {
            "isolation": "debug",
            "end": {"logical_end": str(ticks + 2)},
            "checkpoints": [str(c) for c in checkpoints],
        },
    }
    if static:
        for i in range(members):
            name = f"m{i}"
            document["instances"][name] = {
                "component": "popmember",
                "config": {"period": "1", "payload": asking},
                "launch": local,
            }
            document["connections"] += [
                {"from": f"{name}.act", "to": "world.act"},
                {"from": "world.act_reply", "to": f"{name}.act_reply"},
            ]
    else:
        document["dynamic_instances"] = [
            {
                "id": "agents",
                "component": "popmember",
                "max_instances": members,
                "connections": [
                    {"from": "instance.act", "to": "world.act"},
                    {"from": "world.act_reply", "to": "instance.act_reply"},
                ],
                "managers": ["world"],
                "launch": local,
            }
        ]
    return document


async def _cell(cell: dict[str, Any]) -> dict[str, Any]:
    """One measurement in this process: a run, or a restore of one."""
    from awere import runs
    from tests.support.schema_packages import pool_from_packages
    from tests.support.soak import ROOT

    root = Path(cell["root"])
    pool = Path(cell["pool"])
    if not pool.exists():
        # The run's packages go into this pool, where its restore finds them.
        pool_from_packages(pool / "schemas", (ROOT / "schemas", ROOT / "blob-schemas"))
    pool /= "components"
    if cell["checkpoint"] is not None:
        live = await runs.restore(root, checkpoint=cell["checkpoint"], pool=pool)
    else:
        document = spec(
            cell["members"],
            cell["ticks"],
            static=cell["static"],
            payload=cell["payload"],
            asking=cell["asking"],
            checkpoints=tuple(cell["checkpoints"]),
        )
        live = await runs.start(document, root, pool=pool, base=ROOT, seed=1)
    cpu = time.process_time()
    await live.drive()
    seconds = time.process_time() - cpu
    result = await live.finish()
    assert result.state == "succeeded", result.state
    found: dict[str, Any] = {"cpu": seconds}
    if cell["checkpoint"] is None:
        with runs.open_run(root) as history:
            found["checkpoints"] = [c.name for c in history.checkpoints()]
    return found


def _run_cell(
    cell: dict[str, Any], environment: dict[str, str], cpus: str | None
) -> dict[str, Any]:
    pinned = ["taskset", "-c", cpus] if cpus else []
    output = subprocess.run(
        [*pinned, sys.executable, "-m", "benchmarks.population_benchmark", "--cell"]
        + [json.dumps(cell)],
        cwd=REPOSITORY,
        env=environment,
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout
    return json.loads(output.splitlines()[-1])


def _trajectory(root: Path, environment: dict[str, str]) -> str:
    """The digest of `awere read trajectory` of the run (it replays the journal), with
    the run id, which differs from run to run, left out."""
    process = subprocess.run(
        [sys.executable, "-m", "awere", "read", "trajectory", "--path", str(root)]
        + ["--jsonl"],
        cwd=REPOSITORY,
        env=environment,
        check=True,
        stdout=subprocess.PIPE,
    )
    text = RUN_ID.sub(b"RUN", process.stdout)
    return hashlib.sha256(text).hexdigest()


def _bytes_per_commit(root: Path) -> float:
    """Journal payload bytes per commit record of the run's first attempt."""
    (store,) = root.glob("**/metadata.sqlite")
    with sqlite3.connect(f"file:{store}?mode=ro", uri=True) as connection:
        total, commits = connection.execute(
            "SELECT sum(length(payload_json)),"
            " sum(record_type = 'run.committed') FROM journal_records"
            " WHERE stream_id LIKE '%:attempt-1'"
        ).fetchone()
    return total / commits


def _measure(
    members: int, arguments: argparse.Namespace, variant: str
) -> dict[str, Any]:
    environment = variant_environment(variant, arguments.baseline_src)
    work = arguments.output / f"n{members}-{variant}"
    short, long = arguments.ticks, 3 * arguments.ticks
    restart = long - arguments.restore_ticks
    base = {
        "members": members,
        "static": arguments.static,
        "payload": arguments.payload,
        "asking": arguments.asking,
        "checkpoint": None,
        "pool": str(work / "pool"),
    }
    cpu: dict[int, float] = {}
    checkpoints: list[str] = []
    for ticks in (short, long):
        root = work / f"t{ticks}"
        shutil.rmtree(root, ignore_errors=True)
        root.parent.mkdir(parents=True, exist_ok=True)
        marks = (restart,) if ticks == long else ()
        cell = {**base, "root": str(root), "ticks": ticks, "checkpoints": marks}
        found = _run_cell(cell, environment, arguments.cpus)
        cpu[ticks] = found["cpu"]
        checkpoints = found["checkpoints"]
    root = work / f"t{long}"
    bytes_per_commit = _bytes_per_commit(root)
    trajectory = _trajectory(root, environment)
    copy = work / "restored"
    shutil.copytree(root, copy)
    restored = _run_cell(
        {
            **base,
            "root": str(copy),
            "ticks": long,
            "checkpoints": [],
            "checkpoint": checkpoints[-1],
        },
        environment,
        arguments.cpus,
    )
    shutil.rmtree(work)
    return {
        "tick": (cpu[long] - cpu[short]) / (long - short),
        "restore": restored["cpu"] / arguments.restore_ticks,
        "bytes": bytes_per_commit,
        "trajectory": trajectory,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, help=OUTPUT_HELP)
    parser.add_argument("--baseline-src", type=Path)
    parser.add_argument("--members", type=int, nargs="+", default=[10, 50, 100])
    parser.add_argument("--static", action="store_true")
    parser.add_argument("--ticks", type=int, default=10)
    parser.add_argument("--restore-ticks", type=int, default=5)
    parser.add_argument("--payload", type=int, default=2_000)
    parser.add_argument("--asking", type=int, default=500)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--cpus", help="run each cell under `taskset -c CPUS`")
    parser.add_argument("--cell", help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    if arguments.cell is not None:
        print(json.dumps(asyncio.run(_cell(json.loads(arguments.cell)))))
        return
    if arguments.output is None:
        parser.error("--output is required")
    arguments.output = new_output(parser, arguments.output)
    variants = ("a", "b") if arguments.baseline_src else ("b",)
    cells = []
    for members in arguments.members:
        rounds: dict[str, list[dict[str, Any]]] = {v: [] for v in variants}
        for _ in range(arguments.rounds):
            for variant in variants:
                rounds[variant].append(_measure(members, arguments, variant))
        found_values = {
            (key, cell[key])
            for cells_of in rounds.values()
            for cell in cells_of
            for key in ("trajectory", "bytes")
        }
        if len(found_values) != 2:
            raise RuntimeError(f"the variants' trajectory or bytes differ at {members}")
        measured = {
            variant: {
                "tick": statistics.median(c["tick"] for c in cells_of),
                "restore": statistics.median(c["restore"] for c in cells_of),
                "bytes": cells_of[0]["bytes"],
                "rounds": cells_of,
            }
            for variant, cells_of in rounds.items()
        }
        cells.append({"members": members, "variants": measured})
        for variant, found in measured.items():
            print(
                f"{members:>5} {variant} tick {found['tick']:8.3f} s"
                f"  restore {found['restore']:8.3f} s/tick"
                f"  {found['bytes']:7.0f} B/commit",
                flush=True,
            )
    results = {
        "python": platform.python_version(),
        "machine": platform.platform(),
        "static": arguments.static,
        "ticks": arguments.ticks,
        "restore_ticks": arguments.restore_ticks,
        "rounds": arguments.rounds,
        "cpus": arguments.cpus,
        "payload": arguments.payload,
        "asking": arguments.asking,
        "cells": cells,
    }
    (arguments.output / "population-benchmark.json").write_text(
        json.dumps(results, indent=2, sort_keys=True) + "\n"
    )


if __name__ == "__main__":
    main()
