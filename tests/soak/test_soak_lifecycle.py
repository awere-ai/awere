"""A long run's whole life: a killed host, a mid-run restore, a derive, export and verify.

Two emitter/sink pairs run for minutes with a checkpoint every few logical seconds.
In one run the host of an emitter kills itself in the middle (SIGKILL); the controller
catches a fresh host up from the last checkpoint's snapshot and the journaled calls
since, and the trajectory must equal that of the same run without the kill. The
run is then restored from a mid-run checkpoint and driven to its end again (same
trajectory), and a run is derived from a later checkpoint with an injection. Both runs
are exported to separate run exports; each verifies completely and shows the same
trajectory. A collection of garbage leaves the history readable.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, cast

import pytest

from awere import runs as runs
from awere.attempt.records import CATCH_UP
from awere.attempt.store import RunStore
from awere.base.experiment_layout import STORE
from awere.evidence import open_evidence
from tests.support.soak import ROOT, every, pool, spec

pytestmark = pytest.mark.soak

SCALE = float(os.environ.get("AWERE_SOAK_SCALE", "1"))
SECONDS = int(300 * SCALE)
STEP = 10
KILL_TICK = SECONDS * 10 // 2 + 7


def _document(**extra: Any) -> dict[str, Any]:
    return spec(
        end=SECONDS,
        pairs=2,
        checkpoints=every(STEP, SECONDS),
        payload=256,
        state_items=500,
        mutate=3,
        evidence=True,
        **extra,
    )


async def _drive(live: runs.Run) -> runs.RunResult:
    async with live:
        await asyncio.wait_for(live.drive(), 3600)
        return await live.finish()


def _trajectory(path: Path) -> dict[str, Any]:
    with runs.open_run(path) as history:
        return history.trajectory().to_json()


def test_the_life_of_a_long_run(tmp_path: Path) -> None:
    marker = tmp_path / "marker"

    reference = runs.run(
        _document(),
        tmp_path / "reference",
        pool=pool(),
        base=ROOT,
        seed=3,
        timeout=3600,
    )
    assert reference.state == "succeeded"
    expected = _trajectory(tmp_path / "reference")

    # A killed host is caught up, and the run cannot be told from the failure-free one.
    killed = runs.run(
        _document(only={"e0": {"kill_at": KILL_TICK, "marker": str(marker)}}),
        tmp_path / "killed",
        pool=pool(),
        base=ROOT,
        seed=3,
        timeout=3600,
    )
    assert killed.state == "succeeded"
    assert marker.exists(), "the host was not killed"
    assert _trajectory(tmp_path / "killed") == expected
    finished = []
    with RunStore(tmp_path / "killed" / STORE, read_only=True) as store:
        for attempt, _ in store.attempts():
            for _, record in store.iterate(attempt):
                if (
                    record.record_type == CATCH_UP
                    and record.payload["phase"] == "finished"
                ):
                    finished.append(len(cast(list[str], record.payload["executions"])))
    assert len(finished) == 1
    # Replayed since the last checkpoint: at most one checkpoint step of the emitter.
    assert 0 < finished[0] <= 3 * STEP * 10 + 10

    # A restore from the middle of the run reaches the same end.
    with runs.open_run(tmp_path / "killed") as history:
        middle = [c for c in history.checkpoints() if c.kind == "scheduled"][
            len(history.checkpoints()) // 2
        ]

    async def restore_and_drive() -> runs.RunResult:
        live = await runs.restore(
            tmp_path / "killed", checkpoint=middle.name, pool=pool()
        )
        return await _drive(live)

    restored = asyncio.run(restore_and_drive())
    assert restored.state == "succeeded"
    assert _trajectory(tmp_path / "killed") == expected

    # A derive from a later checkpoint with an injection adds exactly one acknowledgement to the tail.
    with runs.open_run(tmp_path / "killed") as history:
        late = [c for c in history.checkpoints() if c.kind == "scheduled"][-3]

    async def derive_and_drive() -> runs.RunResult:
        live = await runs.derive(
            tmp_path / "killed",
            tmp_path / "derived",
            checkpoint=late.name,
            pool=pool(),
            changes=[
                runs.Inject("s0", "in", {"n": -1, "data": "injected"}, at=SECONDS - 10)
            ],
        )
        return await _drive(live)

    result = asyncio.run(derive_and_drive())
    assert result.state == "succeeded"
    changed = _trajectory(tmp_path / "derived")
    first = changed["outputs"][0]["position"]
    tail = [o for o in expected["outputs"] if o["position"] >= first]
    assert len(changed["outputs"]) == len(tail) + 1
    injected = [
        o for o in changed["outputs"] if o["sender"] == "s0" and o["value"]["n"] == -1
    ]
    assert len(injected) == 1

    # Each run in its own run export: it verifies completely and reads back the same.
    export = tmp_path / "run.awere-run"
    derived_export = tmp_path / "derived.awere-run"
    exported = runs.export(tmp_path / "killed", export)
    runs.export(tmp_path / "derived", derived_export)
    assert exported.runs == ("killed",)
    with open_evidence(export) as evidence:
        assert sum(1 for _ in evidence.objects()) > 0
    assert runs.inspect(export).run_id == "killed"
    with runs.open_run(derived_export, run_id="derived") as history:
        assert history.trajectory().to_json() == changed
    with runs.open_run(export, run_id="killed") as history:
        assert history.trajectory().to_json() == expected

    # Collecting garbage leaves the history readable.
    runs.gc(tmp_path / "killed", confirm=True)
    assert _trajectory(tmp_path / "killed") == expected
