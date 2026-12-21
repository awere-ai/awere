"""A controller killed mid-run (S7 7.7, 7.3.3): the journal is a consistent
prefix, and a restore from its last checkpoint completes the run.

The controller runs in a child process with in-process hosts. After a
checkpoint, a component hangs in a call (no watchdog), and the parent kills the
child with SIGKILL while that call is open. Records reach the operating system
before outputs are delivered, so nothing committed is lost. The child is also
killed in checkpoint publication: after the closure is put and before the
publication commits, which leaves no checkpoint and no broken record, and right
after the publication commits, which leaves a checkpoint to restore from.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from awere.attempt.history import replay_attempt
from awere.attempt.lockspec import scheduler_spec
from awere.attempt.preparation import latest_lock, restore_run
from awere.attempt.records import CHECKPOINT_PUBLISHED, COMMIT
from awere.attempt.store import RunStore
from awere.values.storage import MetadataKind
from tests.support.run_fakes import fake_planner, fake_policy
from tests.support.run_runs import (
    pool_for,
    reference,
    start_scenario,
    stored_trajectory,
)
from tests.unit.test_sched_properties import FAMILIES

_ROOT = Path(__file__).parents[2]

_CHILD = """
import asyncio, os, signal, sys
from pathlib import Path
from awere.attempt.records import CHECKPOINT_PUBLISHED
from awere.attempt.store import RunStore
from tests.support.run_fakes import Fault
from tests.support.run_runs import pool_for, start_scenario
from tests.unit.test_sched_properties import FAMILIES

moment = sys.argv[3]
append = RunStore.append

def killing(self, attempt_id, records):
    publishing = any(r.record_type == CHECKPOINT_PUBLISHED for r in records)
    if publishing and moment == "publishing":
        os.kill(os.getpid(), signal.SIGKILL)
    sequence = append(self, attempt_id, records)
    if publishing and moment == "published":
        os.kill(os.getpid(), signal.SIGKILL)
    return sequence

RunStore.append = killing

async def main():
    scenario = FAMILIES["graph"](int(sys.argv[2]))
    names = {d.name for d in scenario.spec.instances}
    first = "c1"
    pool = pool_for(scenario, faults=[Fault(first, "hang", call=5)])
    controller = await start_scenario(Path(sys.argv[1]), scenario, pool, snapshot=names)
    task = asyncio.create_task(controller.run())
    for _ in range(4):
        await asyncio.sleep(0)
    await controller.checkpoint()
    while pool.live_calls.get(first, 0) < 5:
        await asyncio.sleep(0.001)
    print("open", flush=True)
    await task

asyncio.run(main())
"""


async def _no_sleep(seconds: float) -> None:
    del seconds


@pytest.mark.parametrize("moment", ["open", "publishing", "published"])
def test_a_killed_controller_leaves_a_consistent_prefix_and_restores(
    tmp_path: Path, moment: str
) -> None:
    seed = 1
    scenario = FAMILIES["graph"](seed)
    names = {d.name for d in scenario.spec.instances}
    root = tmp_path / "store"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(_ROOT), str(_ROOT / "src"), environment.get("PYTHONPATH", "")]
    )
    process = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(root), str(seed), moment],
        stdout=subprocess.PIPE,
        cwd=_ROOT,
        env=environment,
        start_new_session=True,
    )
    try:
        assert process.stdout is not None
        if moment == "open":
            assert process.stdout.readline().strip() == b"open"
            os.kill(process.pid, signal.SIGKILL)
        assert process.wait(30) == -signal.SIGKILL
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    if moment != "open":
        # A crash state: a writer opens it first (S7 7.4.1 item 4).
        RunStore(root).close()
    with RunStore(root, read_only=True) as store:
        ((attempt_id, attempt),) = store.attempts()
        assert attempt["state"] == "running"  # the crash left no end
        records = store.read(attempt_id)
        sequences = [sequence for sequence, _ in records]
        assert sequences == list(range(1, len(records) + 1))  # gap-free
        # The prefix folds and every consequence follows its record.
        replayed = replay_attempt(store, attempt_id, attempt)
        assert replayed.fold is not None
        types = [record.record_type for _, record in records]
        if moment == "publishing":
            assert CHECKPOINT_PUBLISHED not in types
            return
        assert CHECKPOINT_PUBLISHED in types
        if moment == "open":
            assert types.index(CHECKPOINT_PUBLISHED) < len(types) - 1
            assert COMMIT in types[types.index(CHECKPOINT_PUBLISHED) :]
        name = next(
            r.payload["name"]
            for _, r in records
            if r.record_type == CHECKPOINT_PUBLISHED
        )
        schedule = scheduler_spec(latest_lock(store))

    async def restore() -> str:
        controller = await restore_run(
            root,
            str(name),
            fake_planner(
                schedule,
                fake_policy(scenario.spec, snapshot=names),
                pool_for(scenario),
            ),
            sleep=_no_sleep,
        )
        state = await controller.run()
        controller.store.close()
        return state

    assert asyncio.run(restore()) == "succeeded"
    with RunStore(root, read_only=True) as store:
        attempts: Any = dict(store.attempts())
        assert attempts["R:attempt-1"]["state"] == "interrupted"
        if moment == "open":
            assert attempts["R:attempt-2"]["superseded"] > 0
    assert stored_trajectory(root) == reference(scenario)


_DERIVE_CHILD = """
import asyncio, os, signal, sys
from pathlib import Path
from awere.attempt.preparation import derive_run
from awere.storage.objects import store
from tests.support.run_fakes import fake_planner, fake_policy
from tests.support.run_runs import pool_for
from tests.unit.test_sched_properties import FAMILIES

# Every object of the closure is a batch of its own; die after the second.
store._SPILL_BYTES = 1
spill = store.LocalObjectStore._spill
spills = []

def killing(self):
    spill(self)
    if self._owned:
        spills.append(1)
        if len(spills) == 2:
            os.kill(os.getpid(), signal.SIGKILL)

store.LocalObjectStore._spill = killing
scenario = FAMILIES["graph"](1)
names = {d.name for d in scenario.spec.instances}
asyncio.run(derive_run(
    Path(sys.argv[1]), sys.argv[3], Path(sys.argv[2]), "D",
    fake_planner(scenario.spec, fake_policy(scenario.spec, snapshot=names),
                 pool_for(scenario)),
))
"""


def test_a_derive_killed_between_batches_of_its_closure_leaves_an_abandoned_start(
    tmp_path: Path,
) -> None:
    """Architecture §9: rows committed before the derived run's record."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    source = tmp_path / "source"

    async def run_source() -> str:
        controller = await start_scenario(
            source, scenario, pool_for(scenario), snapshot=names
        )
        task = asyncio.create_task(controller.run())
        for _ in range(6):
            await asyncio.sleep(0)
        published = await controller.checkpoint()
        await task
        controller.store.close()
        return published.checkpoint.name

    name = asyncio.run(run_source())
    target = tmp_path / "derived"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(_ROOT), str(_ROOT / "src"), environment.get("PYTHONPATH", "")]
    )
    process = subprocess.run(
        [sys.executable, "-c", _DERIVE_CHILD, str(source), str(target), name],
        cwd=_ROOT,
        env=environment,
        timeout=120,
    )
    assert process.returncode == -signal.SIGKILL
    with RunStore(target) as store:
        assert store.storage.metadata.list(MetadataKind.RUN) == ()
        assert store.storage.journal.list_streams() == ()
        assert sum(1 for _ in store.storage.objects.stored_objects()) == 2
