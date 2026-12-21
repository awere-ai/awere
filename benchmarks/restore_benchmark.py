"""What restore, derive and reading a run cost against the length of its journal.

Run from the repository root in the development environment::

    uv run python -m benchmarks.restore_benchmark --output /path/to/work \\
        --baseline-src /path/to/older/tree/src

For each length, this tree makes one real run of ``tests/support/soak_components``:
closed emitter/sink pairs with a message of ``--payload`` characters (the default gives
records comparable in size to a large population run), and one
scheduled checkpoint halfway through. The same store is then measured by each variant,
interleaved for ``--rounds`` rounds, each measurement in a new process: ``a`` is the
tree under ``--baseline-src`` (put first on the module path, optional), ``b`` this tree.

* ``summary``, ``checkpoints``, ``records``, ``trajectory``: the ``awere read`` command;
* ``restore`` and ``derive``: seconds until the attempt has started, from a new copy of
  the store; ``end``: the rest of that restore, from stop until the result of the attempt
  exists; ``counts``: then reading the batch and output counts the command line prints;
  ``peak``: the peak resident MiB of the process after that, ``start`` the same when the
  attempt had started (the attempt's own hosts are other processes);
* ``export``: seconds to write a run export of the store.

``records`` streams the journal and ``trajectory`` and ``counts`` fold it to verify the
run. ``export`` copies the run's records and objects. Continuation startup and stopping
are measured separately from the trajectory counts. Each sample's standard output
digests and full export content root must match the first sample.

Results are printed and written as ``restore-benchmark.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import platform
import resource
import shutil
import statistics
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

from awere import runs
from awere.attempt.records import COMMIT
from benchmarks._work import OUTPUT_HELP, REPOSITORY, new_output, variant_environment
from tests.support.soak import ROOT, journal_counts, pool, spec, tree_size

PERIOD = Fraction(1, 10)
COMMITS_PER_TICK = 2
"""A closed pair commits the emitter's tick and the sink's input."""
READS = ("summary", "checkpoints", "records", "trajectory")


async def _make(root: Path, commits: int, pairs: int, payload: int) -> str:
    """Make the run; return the name of its checkpoint."""
    ticks = commits // (COMMITS_PER_TICK * pairs)
    end = int(ticks * PERIOD) + 1
    halfway = end // 2
    document = spec(
        end=end,
        pairs=pairs,
        period=str(PERIOD),
        payload=payload,
        checkpoints=(halfway,),
    )
    live = await runs.start(document, root, pool=pool(), base=ROOT, seed=1)
    await live.drive()
    await live.finish()
    with runs.open_run(root) as history:
        return history.checkpoints()[0].name


def _peak_mib() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


async def _continue(cell: dict[str, Any]) -> dict[str, Any]:
    root, verb, checkpoint = Path(cell["root"]), cell["verb"], cell["checkpoint"]
    components = Path(cell["pool"])
    if verb == "export":
        began = time.perf_counter()
        exported = runs.export(root, Path(cell["target"]), allow_unencrypted=True)
        return {
            "export": time.perf_counter() - began,
            "root": exported.content_root,
        }
    began = time.perf_counter()
    if verb == "restore":
        live = await runs.restore(root, checkpoint=checkpoint, pool=components)
    else:
        live = await runs.derive(
            root, cell["target"], checkpoint=checkpoint, pool=components
        )
    started = time.perf_counter()
    start_peak = _peak_mib()
    live.stop(now=True)
    result = await live.finish()
    finished = time.perf_counter()
    counts = getattr(result, "counts", None)
    if counts is not None:  # the command line prints these
        counts()
    else:  # before the result held its trajectory lazily
        len(result.trajectory.batches) + len(result.trajectory.outputs)
    return {
        verb: started - began,
        "end": finished - started,
        "counts": time.perf_counter() - finished,
        "start": start_peak,
        "peak": _peak_mib(),
    }


def _read(what: str, root: Path, environment: dict[str, str]) -> tuple[float, str]:
    began = time.perf_counter()
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; from awere.cli import main; sys.exit(main(sys.argv[1:]))",
            "read",
            what,
            "--path",
            str(root),
            "--jsonl" if what in ("records", "trajectory") else "--json",
        ],
        cwd=REPOSITORY,
        env=environment,
        stdout=subprocess.PIPE,
    )
    assert process.stdout is not None
    digest = hashlib.sha256()
    while chunk := process.stdout.read(1 << 20):
        digest.update(chunk)
    if process.wait() != 0:
        raise RuntimeError(f"read {what} failed")
    return time.perf_counter() - began, digest.hexdigest()


def _continued(
    verb: str, root: Path, checkpoint: str, work: Path, environment: dict[str, str]
) -> dict[str, Any]:
    copy, target = work / "copy", work / "target"
    shutil.rmtree(copy, ignore_errors=True)
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(root, copy)
    if verb == "export":
        target.mkdir()
    cell = {
        "root": str(copy),
        "verb": verb,
        "checkpoint": checkpoint,
        "target": str(target / "run.awere-run") if verb == "export" else str(target),
        "pool": str(pool()),
    }
    output = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.restore_benchmark",
            "--cell",
            json.dumps(cell),
        ],
        cwd=REPOSITORY,
        env=environment,
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout
    shutil.rmtree(copy)
    shutil.rmtree(target, ignore_errors=True)
    return json.loads(output.splitlines()[-1])


def _measure(
    root: Path, checkpoint: str, work: Path, variant: str, baseline: Path | None
) -> tuple[dict[str, float], dict[str, str]]:
    environment = variant_environment(variant, baseline)
    seconds: dict[str, float] = {}
    outputs: dict[str, str] = {}
    for what in READS:
        seconds[what], outputs[what] = _read(what, root, environment)
    seconds.update(_continued("derive", root, checkpoint, work, environment))
    seconds.update(_continued("restore", root, checkpoint, work, environment))
    exported = _continued("export", root, checkpoint, work, environment)
    outputs["export"] = str(exported.pop("root"))
    seconds.update(exported)
    return seconds, outputs


def _length(
    commits: int, arguments: argparse.Namespace, variants: tuple[str, ...]
) -> dict[str, Any]:
    work = arguments.output / f"c{commits}"
    root = work / "run"
    work.mkdir()
    checkpoint = asyncio.run(_make(root, commits, arguments.pairs, arguments.payload))
    samples: dict[str, list[dict[str, float]]] = {v: [] for v in variants}
    first: dict[str, str] | None = None
    for round_index in range(arguments.rounds):
        for variant in variants:
            seconds, outputs = _measure(
                root, checkpoint, work, variant, arguments.baseline_src
            )
            if first is None:
                first = outputs
            elif outputs != first:
                different = [key for key in first if outputs[key] != first[key]]
                raise RuntimeError(
                    f"variant {variant}, round {round_index + 1} differs from "
                    f"the first sample: {different}"
                )
            samples[variant].append(seconds)
    counts = journal_counts(root)
    found = {
        "commits": counts[COMMIT],
        "records": sum(counts.values()),
        "store_bytes": tree_size(root),
        "seconds": {
            variant: {
                key: statistics.median(sample[key] for sample in cells)
                for key in cells[0]
            }
            for variant, cells in samples.items()
        },
    }
    shutil.rmtree(work)
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, help=OUTPUT_HELP)
    parser.add_argument("--baseline-src", type=Path)
    parser.add_argument(
        "--commits", type=int, nargs="+", default=[2_000, 8_000, 30_000]
    )
    parser.add_argument("--pairs", type=int, default=5)
    parser.add_argument("--payload", type=int, default=2_000)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--cell", help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    if arguments.cell is not None:
        print(json.dumps(asyncio.run(_continue(json.loads(arguments.cell)))))
        return
    if arguments.output is None:
        parser.error("--output is required")
    if arguments.rounds < 1:
        parser.error("--rounds must be at least one")
    work = arguments.output = new_output(parser, arguments.output)
    variants = ("a", "b") if arguments.baseline_src else ("b",)
    cells = [_length(commits, arguments, variants) for commits in arguments.commits]
    results = {
        "python": platform.python_version(),
        "machine": platform.platform(),
        "pairs": arguments.pairs,
        "payload": arguments.payload,
        "rounds": arguments.rounds,
        "cells": cells,
    }
    (work / "restore-benchmark.json").write_text(
        json.dumps(results, indent=2, sort_keys=True) + "\n"
    )
    keys = (*READS, "derive", "restore", "end", "counts", "start", "peak", "export")
    print(f"{'commits':>8} {'MiB':>6} {'':>2}" + "".join(f"{k:>12}" for k in keys))
    for cell in cells:
        for variant in variants:
            seconds = cell["seconds"][variant]
            print(
                f"{cell['commits']:>8} {cell['store_bytes'] >> 20:>6} {variant:>2}"
                + "".join(f"{seconds[key]:>12.2f}" for key in keys)
            )


if __name__ == "__main__":
    main()
