"""Runs, commands, and journal records from a controller using in-process hosts (S10, S7)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.fold import Fold
from awere.attempt.hosts import MeasuredClock, Outputs
from awere.attempt.records import (
    ATTEMPT_ENDED,
    ATTEMPT_STARTED,
    CALL,
    COMMIT,
    HOST_STARTED,
    INITIALIZED,
    OUTPUT_DIRECTORIES,
)
from awere.attempt.store import RunStore
from awere.schedule.engine import Scheduler
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    DurationSource,
    ScheduleSpec,
    TimerSet,
)
from awere.version import __version__
from tests.support.run_fakes import FakeHost
from tests.support.run_runs import (
    pool_for,
    reference,
    scheduler_harness,
    start_scenario,
    stored_trajectory,
)
from tests.support.schedule_harness import Sdk
from tests.unit.test_sched_properties import FAMILIES, Scenario

SEEDS = 8

pytestmark = pytest.mark.usefixtures(scheduler_harness.__name__)


def test_measured_deadline_uses_the_last_blocker_and_earliest_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("World", run_ending=True),
            ComponentDecl("peer"),
            *(ComponentDecl(n, duration=DurationSource.MEASURED) for n in "AB"),
        ),
        connections=tuple(
            Connection(n, "out", "World", "in") for n in ("A", "B", "peer")
        ),
    )
    timers = {"A": 0, "B": 0, "peer": 2, "World": 6}
    scenario = Scenario(
        spec,
        lambda: {
            n: Sdk(lambda *_: pytest.fail("no dispatch"), initial=[TimerSet("go", t)])
            for n, t in timers.items()
        },
        {},
        {},
    )
    pool = pool_for(scenario)
    clocks = {"A": MeasuredClock(1000, 3), "B": MeasuredClock(1500, 3)}

    def measuring(host: FakeHost) -> MeasuredClock | None:
        return clocks.get(host.launch.instance)

    monkeypatch.setattr(pool, "measuring", measuring)

    async def main() -> None:
        controller = await start_scenario(tmp_path, scenario, pool)
        with controller.store:
            for name in "AB":
                controller.fold_required.call(name)
            elapsed = {"A": 0, "B": 0}
            view = controller.scheduler.view(elapsed)
            assert controller.scheduler.callable(view=view) == ()
            # At w = 2, X_peer = (2, 1) releases the batch at (2, 0).
            deadline = controller._measured_deadline(view, elapsed)
            assert deadline == 1500 + 666_666_667
            assert (
                controller.scheduler.callable(
                    {n: c.ticks_at(deadline - 1) for n, c in clocks.items()}
                )
                == ()
            )
            assert controller.scheduler.callable(
                {n: c.ticks_at(deadline) for n, c in clocks.items()}
            ) == ("peer",)
            # If B has answered and is transferring objects, no amount of
            # growth by A can clear B's fixed bound. Wait for a real event.
            del clocks["B"]
            assert controller._measured_deadline(view, elapsed) is None

    asyncio.run(main())


def test_measured_progress_is_published_in_calls_commits_and_framework_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = FAMILIES["graph"](0)
    pool = pool_for(scenario)
    duration = pool.durations
    assert duration is not None
    pool.durations = lambda name, request: max(1, duration(name, request))
    monkeypatch.setattr(pool, "elapsed", lambda host: 1)
    stepped: list[dict[str, int]] = []
    step = Fold.step

    def observed_step(self: Fold, elapsed: Any = None) -> Any:
        stepped.append(dict(elapsed or {}))
        return step(self, elapsed)

    monkeypatch.setattr(Fold, "step", observed_step)

    async def main() -> None:
        controller = await start_scenario(tmp_path / "s", scenario, pool)
        try:
            assert await controller.run() == "succeeded"
            records = [r for _, r in controller.store.read(controller.attempt_id)]
            for kind in (CALL, COMMIT):
                assert any(
                    r.record_type == kind and r.payload["elapsed"] for r in records
                )
            assert any(stepped)
        finally:
            controller.store.close()

    asyncio.run(main())
    assert stored_trajectory(tmp_path / "s")


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_a_run_gives_the_reference_trajectory_and_its_journal_replays(
    family: str, tmp_path: Path
) -> None:
    for seed in range(SEEDS):
        scenario = FAMILIES[family](seed)
        expected = reference(scenario)

        async def main() -> str:
            pool = pool_for(scenario, seed=seed)
            controller = await start_scenario(
                tmp_path / f"{family}-{seed}", scenario, pool
            )
            state = await controller.run()
            controller.store.close()
            return state

        assert asyncio.run(main()) == "succeeded"
        assert stored_trajectory(tmp_path / f"{family}-{seed}") == expected, (
            family,
            seed,
        )


def test_recording_protection_preserves_the_reference_trajectory(
    tmp_path: Path,
) -> None:
    scenario = FAMILIES["graph"](0)
    expected = reference(scenario)
    for protected in (False, True):
        root = tmp_path / str(protected)

        async def record() -> None:
            controller = await start_scenario(
                root, scenario, pool_for(scenario), protect_data=protected
            )
            with controller.store:
                assert await controller.run() == "succeeded"
                assert controller.store.run()[1]["protect_data"] is protected

        asyncio.run(record())
        assert stored_trajectory(root) == expected


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_a_dispatched_call_uses_the_view_of_its_callable_check(
    family: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The controller asks which components are callable and calls the first one
    from the same view of the scheduler's state: a call builds no view of its own,
    which with N live components costs a search of the graph per call."""
    built: list[str] = []
    view, build_call = Scheduler.view, Scheduler.build_call
    calling = False

    def counted_view(self: Scheduler, *args: Any, **kwargs: Any) -> Any:
        if calling:
            built.append("view")
        return view(self, *args, **kwargs)

    def counted_call(self: Scheduler, *args: Any, **kwargs: Any) -> Any:
        nonlocal calling
        calling = True
        try:
            return build_call(self, *args, **kwargs)
        finally:
            calling = False
            built.append("call")

    monkeypatch.setattr(Scheduler, "view", counted_view)
    monkeypatch.setattr(Scheduler, "build_call", counted_call)
    for seed in range(SEEDS):
        scenario = FAMILIES[family](seed)

        async def main() -> str:
            pool = pool_for(scenario, seed=seed)
            controller = await start_scenario(
                tmp_path / f"{family}-{seed}", scenario, pool
            )
            state = await controller.run()
            controller.store.close()
            return state

        assert asyncio.run(main()) == "succeeded"
    assert "call" in built and "view" not in built, built.count("view")


def test_hosts_close_together_and_their_outputs_are_journaled_in_name_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = FAMILIES["graph"](1)
    pool = pool_for(scenario)
    names = sorted(declared.name for declared in scenario.spec.instances)
    closing: set[str] = set()
    together = 0

    async def close(host: FakeHost, reason: str) -> None:
        nonlocal together
        name = host.launch.instance
        closing.add(name)
        together = max(together, len(closing))
        # A later name closes sooner: one after another, the order would differ.
        await asyncio.sleep(0.01 * (10 - names.index(name)))
        closing.discard(name)
        host.alive = False

    def outputs(instance: str) -> Outputs:
        return Outputs(refused={"out": ("capture_failed", instance)})

    monkeypatch.setattr(pool, "_close", close)
    monkeypatch.setattr(pool, "output_directories", outputs)

    async def main() -> None:
        controller = await start_scenario(tmp_path / "s", scenario, pool)
        assert await controller.run() == "succeeded"
        controller.store.close()

    asyncio.run(main())
    with RunStore(tmp_path / "s", read_only=True) as store:
        ((attempt_id, _),) = store.attempts()
        records = [r for _, r in store.read(attempt_id)]
    assert records[-1].record_type == ATTEMPT_ENDED
    ended = records[-1 - together : -1]
    assert [r.record_type for r in ended] == [OUTPUT_DIRECTORIES] * together
    journaled = [str(r.payload["instance"]) for r in ended]
    assert together > 1 and journaled == sorted(journaled)


def test_the_attempt_starts_and_ends_in_its_journal(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)

    async def main() -> None:
        controller = await start_scenario(tmp_path / "s", scenario, pool_for(scenario))
        await controller.run()
        controller.store.close()

    asyncio.run(main())
    with RunStore(tmp_path / "s", read_only=True) as store:
        ((attempt_id, attempt),) = store.attempts()
        assert attempt_id == "R:attempt-1"
        assert attempt["state"] == "succeeded"
        records = store.read(attempt_id)
        assert records[0][1].record_type == ATTEMPT_STARTED
        assert records[0][1].payload["framework_version"] == __version__
        assert store.run()[1]["framework_version"] == __version__
        # Each launch is journaled with the host's claim before `initialize`.
        launched = [r for _, r in records if r.record_type == HOST_STARTED]
        assert launched and {r.payload["instance"] for r in launched} == set(
            cast(dict[str, str], attempt["sources"])
        )
        assert INITIALIZED in [r.record_type for _, r in records]
        assert records[-1][1].record_type == ATTEMPT_ENDED
