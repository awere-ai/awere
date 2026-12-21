"""Measure run-property workloads. L2 measurements require a real backend.

python -m tests.support.run_budget --round r3 --backend l2 --output /persistent/r3-budget.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path
from time import perf_counter
from typing import Any
from unittest.mock import patch

from awere.image.store import Store
from awere.sandbox import planning
from tests.support.run_l2 import prepare, representative
from tests.support.run_properties import Action, Case, execute_case, metadata
from tests.support.sandbox_image import install_host_image, sandbox_backend


def measure(backend: str, root: Path) -> dict[str, Any]:
    case = Case(family="request")
    started = perf_counter()
    resolver = prepare(root / "fixture", "sha256:" + "0" * 64)
    packing = perf_counter() - started
    setup = {"packing_seconds": packing}
    environment = {}
    if backend == "l2":
        started = perf_counter()
        store = Store(root / "images")
        image = install_host_image(store, root / "image-build")
        environment["AWERE_IMAGE_STORE"] = str(store.root)
        setup["image_seconds"] = perf_counter() - started
        # prepare a new copy pinned to the real image; cached packing is reused.
        started = perf_counter()
        resolver = prepare(root / "pinned", image)
        setup["pinned_fixture_seconds"] = perf_counter() - started

    async def one(directory: Path) -> dict[str, Any]:
        if backend == "l2":
            return await representative(directory, resolver, case)
        started = perf_counter()
        # Construction/controller/store/digest cost only: this is no L2 estimate.
        results = [await execute_case(case, directory / str(i)) for i in range(4)]
        return {
            "seconds": perf_counter() - started,
            "executions": 4,
            "digests": [result["digest"] for result in results],
        }

    with (
        patch.dict(os.environ, environment),
        patch.object(planning, "BACKENDS", (sandbox_backend,)),
    ):
        cold = asyncio.run(one(root / "cold"))
        warm = asyncio.run(one(root / "warm"))
    return {
        "backend": backend,
        "metadata": metadata(),
        "setup": setup,
        "cold": cold,
        "warm": warm,
        "cold_total_seconds": sum(setup.values()) + float(cold["seconds"]),
        "counts_adopted": False,
        "budget": {"added_seconds_ceiling": 30, "baseline_fraction_ceiling": 0.05},
    }


def measure_r3(root: Path) -> dict[str, Any]:
    """Cold/warm branch workload: 36 compared plus 3 live preparation executions.

    This sequential accounting isolates work and setup; only the manager's
    differential eight-worker gate measures the elapsed acceptance ceilings.
    """
    from tests.support.run_continuation import continuation, l2_fixture

    cases = [
        Case(family=family, actions=(Action(1, 3), Action(6, 5)), horizon=10)
        for family in ("graph", "request", "group")
        for _ in range(2)
    ]
    cases += [
        Case(network=stratum, actions=(Action(1, 3), Action(6, 5)), horizon=10)
        for stratum in ("sequential", "tagged", "open-task")
    ]
    started = perf_counter()
    store = Store(root / "images")
    image = install_host_image(store, root / "image-build")
    image_seconds = perf_counter() - started
    samples: dict[str, Any] = {}
    with (
        patch.dict(os.environ, {"AWERE_IMAGE_STORE": str(store.root)}),
        patch.object(planning, "BACKENDS", (sandbox_backend,)),
    ):
        for temperature in ("cold", "warm"):
            started = perf_counter()
            entries = []
            for index, case in enumerate(cases):
                work = root / temperature / str(index)
                setup_started = perf_counter()
                entry: dict[str, Any] = {}

                async def execute():
                    resolver, digest = await l2_fixture(
                        work / "fixture", image, case, entry
                    )
                    await continuation(work, resolver, case, digest, entry)

                asyncio.run(execute())
                entry["total_seconds"] = perf_counter() - setup_started
                entries.append(entry)
            samples[temperature] = {
                "seconds": perf_counter() - started,
                "examples": len(entries),
                "executions": sum(e["executions"] for e in entries),
                "digest_reads": sum(e["digest_reads"] for e in entries),
                "preparation_executions": sum(
                    e.get("preparation", {}).get("executions", 0) for e in entries
                ),
                "total_executions": sum(
                    e["executions"] + e.get("preparation", {}).get("executions", 0)
                    for e in entries
                ),
                "cases": entries,
            }
    return {
        "backend": "l2",
        "round": "r3",
        "metadata": metadata(),
        "image_seconds": image_seconds,
        **samples,
        "cold_total_seconds": image_seconds + samples["cold"]["seconds"],
        "counts_adopted": False,
        "budget": {"added_seconds_ceiling": 30, "baseline_fraction_ceiling": 0.05},
        "note": "Fixed witnesses and pytest scheduling overhead belong to the differential gate measurement.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--round", choices=("r1", "r3"), default="r1")
    parser.add_argument("--backend", choices=("inprocess", "l2"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="property-budget-") as work:
        if args.round == "r3":
            if args.backend != "l2":
                parser.error("continuation budget certification requires --backend l2")
            result = measure_r3(Path(work))
        else:
            result = measure(args.backend, Path(work))
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
