"""Pin lock and journal digests of runs without directed delivery."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path

from awere.attempt.store import RunStore, thaw
from awere.base.canonical import canonical_bytes, sha256_text
from awere.lock.planning import plan
from awere.lock.runspec import RunSpec
from tests.support.lock_fixtures import (
    instance,
    manifest,
    port,
    run_spec,
    stub_resolver,
)
from tests.support.run_fakes import fake_lock
from tests.support.run_runs import pool_for, start_scenario
from tests.unit.test_sched_properties import FAMILIES, Scenario, population_scenario

GOLDEN_CURRENT = {
    "graph-journal": "sha256:6bb699c5574b7c960dae9b7f537e996665c2d75b38db84c16b03283f34db5edc",
    "graph-lock": "sha256:800e6df6e5cbbde776d38590ff674d5b125a1eba9b9ab17bc6af272ade56dd3f",
    "planned-lock": "sha256:e8f56cff02cf1005c61996c10932a0d59959a7712988c98d0121ea8c229394b9",
    "population-journal": "sha256:cebb7f1ab8516ce367fa1911aa00499c87085d1c2aa6dea07380e62fe66e8c60",
    "population-lock": "sha256:4a1514c16fad8c3c74e23f875913ef69acd88ae8b0d8fe9984d9e24c17864fc5",
    "population-requests-journal": "sha256:d1209ab2a03f1186dabb6971f83c1b2990726ee4be89843592d47aa044b8352f",
    "population-requests-lock": "sha256:c7ce92231cd5e0b997c1f1ad6de6dd621d5efbcf57803d290764955ac6456f31",
    "requests-journal": "sha256:23ce1265fda2e74a846b22fb44a67981f0ef2d7715435001270304c5cf2a37c5",
    "requests-lock": "sha256:2670f3c4017683924538e339f9621a8c77794e73ae58bf9a66f272dc41764c76",
}


def _journal(root: Path) -> str:
    lines: list[object] = []
    with RunStore(root, read_only=True) as store:
        for stream in store.storage.journal.list_streams():
            for record in store.storage.journal.read(stream.stream_id):
                if record.record_type != "run.attempt_started":
                    lines.append(
                        [
                            record.record_type,
                            record.record_version,
                            thaw(record.payload),
                        ]
                    )
    return sha256_text(canonical_bytes(lines))


REQUEST_FAMILY = "population-requests"
"""A population requester that sends `add` and `remove` as requests with a `request_id`,
holds the framework's replies with `wake_on: timers`, and has a checkpoint at every
instant, so that a reply waits in the framework state across a checkpoint. The framework
answers such a request with a reply that has no `reply_to` (S3 3.8)."""


def _scenario(family: str, seed: int) -> Scenario:
    if family != REQUEST_FAMILY:
        return FAMILIES[family](seed)
    scenario = population_scenario(seed, requests=True)
    spec = dataclasses.replace(scenario.spec, checkpoints=tuple(range(40)))
    return dataclasses.replace(scenario, spec=spec)


def _run(root: Path, family: str, seed: int) -> str:
    scenario = _scenario(family, seed)

    async def main() -> None:
        controller = await start_scenario(
            root,
            scenario,
            pool_for(scenario),
            workers=1,
            snapshot={decl.name for decl in scenario.spec.instances},
        )
        await controller.run()
        controller.store.close()

    asyncio.run(main())
    return _journal(root)


def _planned_lock() -> str:
    """The digest of a lock from manifests without directed delivery."""
    resolver = stub_resolver(
        a=manifest([port("in", "in"), port("out", "out")]),
        b=manifest([port("in", "in"), port("out", "out")]),
    )
    result = plan(
        RunSpec.from_document(
            run_spec(
                {"x": instance("a"), "y": instance("b")},
                connections=[("x.out", "y.in"), ("y.out", "x.in")],
            )
        ),
        resolver,
        seed_source=lambda: 7,
    )
    assert result.lock is not None
    return result.lock.digest


def fingerprints(scratch: Path) -> dict[str, str]:
    found = {"planned-lock": _planned_lock()}
    for family in (*sorted(FAMILIES), REQUEST_FAMILY):
        scenario = _scenario(family, 1)
        lock = fake_lock(scenario.spec, preset="hold", recording="full")
        found[f"{family}-lock"] = lock.digest
        found[f"{family}-journal"] = _run(scratch / family, family, 1)
    return found


def test_locks_and_current_journals_match_the_pins(tmp_path: Path) -> None:
    assert fingerprints(tmp_path) == GOLDEN_CURRENT


if __name__ == "__main__":
    import sys

    print(json.dumps(fingerprints(Path(sys.argv[1])), indent=4, sort_keys=True))
