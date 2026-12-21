"""The streamed trajectory yields what `run_trajectory` holds, in memory that stays flat.

Every family of scheduling scenarios is run, stopped at a checkpoint and restored
(two attempts, the second joined to the first at the checkpoint's cut) and derived;
each part of the streamed trajectory must equal the same part of the held one, also
when the chunks are tiny (many spilled runs, several rounds of merging).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from awere import runs
from awere.attempt import trajectory_stream
from awere.attempt.history import run_trajectory
from awere.attempt.store import RunStore
from awere.attempt.trajectory_stream import PARTS, Part, stream_trajectory
from tests.support.run_runs import pool_for, scheduler_harness, start_scenario
from tests.unit.test_run_restore import _derive, _restore, _run_with_checkpoint
from tests.unit.test_sched_properties import FAMILIES

pytestmark = pytest.mark.usefixtures(scheduler_harness.__name__)


def _streamed(store: RunStore, part: Part) -> tuple[list[object], object]:
    items, end = stream_trajectory(store, part)
    found = list(items)
    return found, end()


def _same_as_held(store: RunStore) -> None:
    held = run_trajectory(store)
    digest, ended = trajectory_stream.trajectory_digest(store)
    assert digest == held.digest()
    assert ended == (held.end is not None)
    for part in PARTS:
        found, end = _streamed(store, part)
        assert found == list(getattr(held, part)), part
        assert end == held.end


@pytest.mark.parametrize("chunk", [4096, 3])
@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_a_restored_and_a_derived_run_stream_their_held_trajectory(
    family: str, chunk: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trajectory_stream, "CHUNK_RECORDS", chunk)
    monkeypatch.setattr(trajectory_stream, "MERGE_WIDTH", 2)
    monkeypatch.setattr(trajectory_stream, "DRAIN_EVERY", 2)
    for seed in range(2):
        scenario = FAMILIES[family](seed)
        names = {d.name for d in scenario.spec.instances}
        snapshot = names | {f"template-{t.id}" for t in scenario.spec.dynamic_instances}
        root = tmp_path / f"{family}-{seed}"
        name = _run_with_checkpoint(root, scenario, snapshot=snapshot, stop=True)
        with RunStore(root, read_only=True) as store:
            _same_as_held(store)  # one attempt, stopped
        _restore(root, scenario, name, snapshot=snapshot)
        with RunStore(root, read_only=True) as store:
            assert len(store.attempts()) == 2
            _same_as_held(store)  # attempt 2 continues attempt 1 after the cut
        _derive(
            root,
            tmp_path / f"{family}-{seed}-derived",
            scenario,
            name,
            [],
            snapshot=snapshot,
        )
        with RunStore(tmp_path / f"{family}-{seed}-derived", read_only=True) as store:
            _same_as_held(store)
        with runs.open_run(tmp_path / f"{family}-{seed}-derived") as history:

            def locate(run_id: str, checkpoint: str):
                del run_id, checkpoint
                return [root]

            assert (
                history.trajectory_digest(lineage=True, locate=locate)
                == history.lineage_trajectory(locate=locate).digest()
            )
            with runs.open_run(root) as original:
                assert (
                    history.trajectory_digest(lineage=True, locate=locate)
                    == original.trajectory_digest()
                )


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_full_and_digest_recording_have_one_trajectory(
    family: str, tmp_path: Path
) -> None:
    async def run(recording: str) -> str:
        scenario = FAMILIES[family](3)
        root = tmp_path / recording
        controller = await start_scenario(
            root, scenario, pool_for(scenario), recording=recording
        )
        try:
            await controller.run()
        finally:
            controller.store.close()
        with runs.open_run(root) as history:
            digest = history.trajectory_digest()
            assert digest == history.trajectory().digest()
            return digest

    assert asyncio.run(run("full")) == asyncio.run(run("digest"))


def test_the_sorter_holds_one_chunk_and_merges_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(trajectory_stream, "CHUNK_RECORDS", 100)
    monkeypatch.setattr(trajectory_stream, "MERGE_WIDTH", 4)
    sorter = trajectory_stream._Sorted()
    # Descending keys, each twice: equal keys keep their arrival order (stable).
    for number in range(5000):
        sorter.add((-(number // 2),), "A", number, f"r{number}")
        assert len(sorter._buffer) <= 100
    assert len(sorter._runs) == 50
    merged = [entry[4] for entry in sorter.merged()]
    expected = sorted(range(5000), key=lambda n: (-(n // 2), n))
    assert merged == [f"r{n}" for n in expected]
    assert sorter._runs == []  # the temporary files were closed
