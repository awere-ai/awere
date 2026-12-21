"""`iter_records`, `iter_evidence` and `iter_trajectory` give what the lists hold.

A real run of the soak components with evidence is checkpointed and stopped, then
restored and finished: two attempts, the second joined to the first at the cut.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from awere import runs as runs
from awere.attempt.trajectory_stream import Part as TrajectoryPart
from awere.base.refusal import Refused
from tests.support.soak import ROOT, pool, spec

pytestmark = pytest.mark.integration

PARTS: tuple[TrajectoryPart, ...] = (
    "batches",
    "outputs",
    "drops",
    "ends",
    "dynamic_instances",
    "cuts",
)


async def _two_attempts(root: Path) -> None:
    document = spec(end=6, pairs=2, evidence=True, sink_evidence=True)
    live = await runs.start(document, root, pool=pool(), base=ROOT, seed=1)
    task = asyncio.create_task(live.drive())
    controller = live._local.controller
    while controller.scheduler.tau("e0").t_ticks < 2 * live.lock.timebase:
        await asyncio.sleep(0.01)
    info = await live.checkpoint()
    live.stop(now=True)
    await task
    await live.finish()
    restored = await runs.restore(root, checkpoint=info.name, pool=pool())
    await restored.drive()
    await restored.finish()


def test_the_iterators_give_what_the_lists_hold(tmp_path: Path) -> None:
    root = tmp_path / "run"
    asyncio.run(_two_attempts(root))
    with runs.open_run(root) as history:
        attempts = history.attempts()
        assert len(attempts) == 2
        for attempt in attempts:
            assert list(history.iter_records(attempt)) == history.records(attempt)
            assert list(history.iter_records(attempt.id, 3)) == history.records(
                attempt.id, 3
            )
        assert len(history.records(attempts[0])) > 20
        assert tuple(history.iter_evidence()) == history.evidence()
        assert history.evidence()
        trajectory = history.trajectory()
        for part in PARTS:
            assert tuple(history.iter_trajectory(part)) == getattr(trajectory, part)
        assert trajectory.batches and trajectory.outputs
        assert history.end() == trajectory.end
        with pytest.raises(Refused) as refused:
            history.iter_records("nope")
        assert refused.value.refusal.code == "attempt_unknown"
