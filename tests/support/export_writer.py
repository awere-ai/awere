"""A scheduler harness writer killed at a selected persistence boundary."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from awere.attempt.hosts import Evidence, EvidenceSink
from awere.attempt.preparation import derive_run
from awere.attempt.records import (
    ATTEMPT_ENDED,
    ATTEMPT_STARTED,
    CHECKPOINT_PUBLISHED,
    COMMIT,
    EVIDENCE,
    INITIALIZED,
)
from awere.attempt.store import RunStore
from awere.storage.repositories.journal import LocalJournalStore
from tests.support.run_fakes import FakePool, Fault, fake_planner, fake_policy
from tests.support.run_runs import durations_of, pool_for, start_scenario
from tests.support.verifier_corpus import lock_of
from tests.unit.test_sched_properties import FAMILIES


class ObservedPool(FakePool):
    """Emit evidence through the controller on live calls and catch-up."""

    def attach(self, objects: object, evidence: object) -> None:
        self.emit = cast(EvidenceSink, evidence)

    async def _call(self, host, request, *, tag):
        self.emit(
            Evidence(host.launch.instance, request.execution, 1, {"value": 1}, tag=tag)
        )
        return await super()._call(host, request, tag=tag)


async def write(root: Path, *, derive: bool) -> None:
    scenario = FAMILIES["graph"](6)
    name = scenario.spec.instances[0].name
    names = {d.name for d in scenario.spec.instances}
    source = root.with_name("source") if derive else root
    pool = ObservedPool(
        scenario.make,
        scenario.groups,
        durations=durations_of(scenario),
        faults=[Fault(name, call=3)],
    )
    controller = await start_scenario(
        source,
        scenario,
        pool,
        lock=lock_of(scenario.spec),
        snapshot=names,
    )
    try:
        await controller.checkpoint()
        assert await controller.run() == "succeeded"
        assert pool.catch_up_calls
    finally:
        controller.store.close()
    if derive:
        planner = fake_planner(
            scenario.spec,
            fake_policy(scenario.spec, snapshot=names),
            pool_for(scenario),
        )
        await derive_run(source, "cp-1-1", root, "D", planner)


def crash(root: Path, point: str) -> None:
    """Stop only this subprocess. Each hook surrounds a real store operation."""
    append = RunStore.append
    insert = LocalJournalStore.append
    update = RunStore.update_attempt
    create = RunStore.create_run

    def stop(label: str) -> None:
        if label == point:
            os.kill(os.getpid(), signal.SIGKILL)

    def run_record(store, *args, **kwargs):
        result = create(store, *args, **kwargs)
        stop("derived-before-attempt" if kwargs.get("origin") else "before-attempt")
        return result

    def journal(store, attempt, records):
        for row in records:
            if row.record_type == ATTEMPT_STARTED:
                stop("before-start")
            if row.record_type == INITIALIZED:
                stop("before-initialization")
            if row.record_type == CHECKPOINT_PUBLISHED:
                stop("before-publication")
        sequence = append(store, attempt, records)
        for row in records:
            if row.record_type == EVIDENCE:
                stop("catch-up" if row.payload["tag"] else "after-evidence")
            if row.record_type == COMMIT:
                stop("after-commit")
            if row.record_type == ATTEMPT_ENDED:
                stop("before-attempt-update")
        return sequence

    def pending(repo, stream, kind, payload, **kwargs: Any):
        record = insert(repo, stream, kind, payload, **kwargs)
        if kind == COMMIT:
            stop("uncommitted-tail")
        return record

    def metadata(store, attempt, changes):
        update(store, attempt, changes)
        if changes.get("state") == "succeeded":
            stop("before-run-update")

    with (
        patch.object(RunStore, "create_run", run_record),
        patch.object(RunStore, "append", journal),
        patch.object(LocalJournalStore, "append", pending),
        patch.object(RunStore, "update_attempt", metadata),
    ):
        asyncio.run(write(root, derive=point == "derived-before-attempt"))
    raise AssertionError(f"did not reach {point}")


if __name__ == "__main__":
    crash(Path(sys.argv[1]), sys.argv[2])
