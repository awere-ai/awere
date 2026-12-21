"""Overlapping operator orders, from live retries to both readers (S10 10.5)."""

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from awere.attempt.preparation import start_run
from awere.export.construction import create_run_export
from awere.runs.history import open_run
from awere.schedule.model import ComponentDecl, Result, ScheduleSpec, TimerSet
from tests.integration.test_independent_verifier import verify
from tests.support.run_fakes import FakePool, Fault, fake_policy
from tests.support.schedule_harness import Raw
from tests.support.verifier_corpus import lock_of

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("slow", ["a", "b"])
def test_resume_during_relaunch(tmp_path: Path, slow: str) -> None:
    """A fails twice. B retries either before or after the second resume."""
    spec = ScheduleSpec(instances=(ComponentDecl("a"), ComponentDecl("b")), end_time=2)
    lock = lock_of(spec)
    lock = replace(
        lock, instances={k: replace(v, retry="none") for k, v in lock.instances.items()}
    )
    policy = fake_policy(
        spec, overrides={name: {"retry": "none"} for name in lock.instances}
    )
    release = asyncio.Event()

    class Pool(FakePool):
        async def _launch(self, launch: Any):
            if launch.instance == slow and slow in self.live_calls:
                await release.wait()
            return await super()._launch(launch)

        async def _call(self, host: Any, request: Any, *, tag: str | None):
            if slow == "a" and host.launch.instance == "b" and "b" in self.live_calls:
                release.set()
            return await super()._call(host, request, tag=tag)

    pool = Pool(
        lambda: {
            name: Raw([Result(t_end=1)], [TimerSet("first", 1)])
            for name in lock.instances
        },
        faults=[Fault("a", call=None, times=2), Fault("b")],
    )
    root = tmp_path / "store"

    async def run() -> None:
        controller = await start_run(root, "R", lock, spec, policy, pool)
        try:
            assert await controller.run_until_held()
            assert set(controller.open) == {"a", "b"}
            await controller.resume()
            async with asyncio.timeout(5):
                task = asyncio.create_task(controller.run())
                while controller.hold is None:
                    assert not task.done()
                    await asyncio.sleep(0)
                assert set(controller.open) == {"a"}
                await controller.resume()
                release.set()
                assert await task == "succeeded"
        finally:
            controller.store.close()

    asyncio.run(run())
    archive = tmp_path / "run.awere-run"
    create_run_export(root, archive)
    with open_run(archive) as history:
        history.trajectory_digest()
        rows = list(history.iter_records("R:attempt-1"))
        resumes = [i for i, r in rows if r.record_type == "run.resumed"]
        retries = [i for i, r in rows if r.record_type == "run.retried"]
        assert len(resumes) == 2 and len(retries) == 3
        assert sum(i < resumes[1] for i in retries) == (1 if slow == "b" else 2)
    status, report = verify(archive)
    assert status == 0, report["checks"]
