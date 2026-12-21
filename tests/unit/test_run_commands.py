"""Run-control commands and holds (S10 10.2-10.3, 10.7).

pause and resume, the on-demand checkpoint, stop and stop --now, inspect;
holds at start (launch failure), at capture, on a failed member initialize, on
digest recording (catch-up preconditions), on an `unchanged` entry that
does not match the baseline; evaluator failures; violation counts.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from awere.attempt.controller import RunController
from awere.attempt.history import run_trajectory
from awere.attempt.records import (
    CATCH_UP,
    COMMIT,
    FAILURE,
    HOLD,
    HOLD_EXPIRED,
    PAUSED,
    RESUMED,
    RETRY,
    RUN_ENDED,
    STOP,
    Record,
)
from awere.attempt.snapshots import (
    JsonEntry,
    SnapshotViolation,
    UnchangedEntry,
    entry_id,
    resolve,
)
from awere.attempt.store import RunStore
from awere.attempt.values import Hold, RunControlRefused
from awere.base.refusal import RefusalClass
from awere.schedule.model import (
    INSTANCE,
    ComponentDecl,
    DynamicGroup,
    Output,
    PortKind,
    Result,
    ScheduleSpec,
    TimerSet,
)
from tests.support.run_fakes import Fault
from tests.support.run_runs import (
    pool_for,
    reference,
    start_scenario,
    stored_trajectory,
)
from tests.support.schedule_harness import Raw, Reaction, Sdk
from tests.unit.test_sched_properties import FAMILIES, Scenario
from tests.unit.test_trajectory_stream import _same_as_held


def _records(root: Path, attempt: str = "R:attempt-1") -> list[Record]:
    with RunStore(root, read_only=True) as store:
        return [record for _, record in store.read(attempt)]


def test_pause_resume_and_inspect(tmp_path: Path) -> None:
    scenario = FAMILIES["requests"](2)

    async def main() -> None:
        controller = await start_scenario(tmp_path, scenario, pool_for(scenario))
        task = asyncio.create_task(controller.run())
        for _ in range(3):
            await asyncio.sleep(0)
        controller.pause()
        for _ in range(20):
            await asyncio.sleep(0)
        status = controller.inspect()
        assert status.state == "paused"
        assert status.in_flight == ()  # calls in flight completed; none dispatched
        assert status.frontier is not None
        assert set(status.tau) >= {d.name for d in scenario.spec.instances}
        await controller.resume()
        assert await task == "succeeded"
        status = controller.inspect()
        assert status.state == "ended" and status.end is not None
        controller.store.close()

    asyncio.run(main())
    types = [r.record_type for r in _records(tmp_path)]
    assert types.index(PAUSED) < types.index(RESUMED)
    assert stored_trajectory(tmp_path) == reference(scenario)


def test_stop_waits_and_stop_now_records_a_failure_boundary_end(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](3)
    name = scenario.spec.instances[0].name

    async def stop(root: Path, now: bool) -> RunController:
        pool = pool_for(scenario, faults=[Fault(name, "hang", call=2)])
        controller = await start_scenario(root, scenario, pool, watchdog=60.0)
        task = asyncio.create_task(controller.run())
        while (
            name not in controller.inspect().in_flight
            or pool.live_calls.get(name, 0) < 2
        ):
            await asyncio.sleep(0)
        controller.stop(now=now)
        if not now:
            # stop waits for the calls in flight: the hang ends by the watchdog
            await asyncio.sleep(0)
            assert not task.done()
            task.cancel()
            controller.store.close()
            return controller
        assert await task == "stopped"
        controller.store.close()
        return controller

    controller = asyncio.run(stop(tmp_path / "now", True))
    records = _records(tmp_path / "now")
    stop_record = next(r for r in records if r.record_type == STOP)
    assert stop_record.payload["kind"] == "user_stop"
    assert stop_record.payload["excluded"]  # the hanging call is left out
    end: Any = next(r for r in records if r.record_type == RUN_ENDED).payload
    assert end["ends"][0]["condition"] == "user_stop"
    pool: Any = controller.pool
    assert name in pool.terminated
    # The journal folds, with the open call left out of the end state.
    with RunStore(tmp_path / "now", read_only=True) as store:
        trajectory = run_trajectory(store)
        assert trajectory.end is not None and trajectory.end.condition == "user_stop"
        _same_as_held(store)  # also streamed
    asyncio.run(stop(tmp_path / "wait", False))


def test_a_launch_failure_holds_the_start_and_resume_starts(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario, faults=[Fault(name, "launch_failure", operation="launch")]
    )

    async def main() -> str:
        controller = await start_scenario(tmp_path, scenario, pool)
        held = await controller.run_until_held()
        assert isinstance(held, Hold) and held.kind == "start"
        assert controller.fold is None
        await controller.resume()
        state = await controller.run()
        controller.store.close()
        return state

    assert asyncio.run(main()) == "succeeded"
    records = _records(tmp_path)
    assert records[0].record_type == "run.attempt_started"
    assert FAILURE in [r.record_type for r in records]
    assert stored_trajectory(tmp_path) == reference(scenario)


def test_stop_during_last_call_wins_over_quiescence(tmp_path: Path) -> None:
    spec = ScheduleSpec(instances=(ComponentDecl("world"),))
    scenario = Scenario(
        spec, lambda: {"world": Raw([Result(t_end=1)], [TimerSet("only", 1)])}, {}, {}
    )
    pool = pool_for(scenario)

    async def main() -> None:
        controller = await start_scenario(tmp_path, scenario, pool)
        driver = asyncio.create_task(controller.run())
        while not pool.live_calls:
            await asyncio.sleep(0)
        controller.stop()
        assert await driver == "stopped"
        controller.store.close()

    asyncio.run(asyncio.wait_for(main(), 5))
    records = _records(tmp_path)
    assert any(record.record_type == STOP for record in records)
    end: Any = next(
        record.payload for record in records if record.record_type == RUN_ENDED
    )
    assert end["ends"][0]["condition"] == "user_stop"


def test_a_startup_hold_is_persisted_and_refuses_checkpoint(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario, faults=[Fault(name, "launch_failure", operation="launch")]
    )

    async def main() -> None:
        controller = await start_scenario(tmp_path, scenario, pool)
        assert controller.inspect().state == "held"
        with pytest.raises(RunControlRefused) as caught:
            await controller.checkpoint()
        assert caught.value.refusal.code == "checkpoint_unavailable"
        assert controller.store.attempt(controller.attempt_id)["state"] == "held"
        controller.stop()
        assert await controller.run() == "stopped"
        controller.store.close()

    asyncio.run(asyncio.wait_for(main(), 5))


def test_startup_resume_keeps_dispatch_waiting_until_hosts_are_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario, faults=[Fault(name, "launch_failure", operation="launch")]
    )
    clock = [0.0]

    async def main() -> None:
        controller = await start_scenario(
            tmp_path,
            scenario,
            pool,
            preset="unattended",
            clock=lambda: clock[0],
            hold_timeout=5.0,
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        launch = pool.launch

        async def gated_launch(*args: Any) -> Any:
            entered.set()
            await release.wait()
            return await launch(*args)

        monkeypatch.setattr(pool, "launch", gated_launch)
        driver = asyncio.create_task(controller.run())
        resuming = asyncio.create_task(controller.resume())
        await entered.wait()
        clock[0] = 6.0
        controller._wake.set()
        for _ in range(10):
            await asyncio.sleep(0)
        if driver.done():
            await driver
            pytest.fail("the attempt ended while the host was still launching")
        assert controller.fold is None
        assert controller.inspect().state == "starting"
        assert controller.store.attempt(controller.attempt_id)["state"] == "starting"
        release.set()
        await resuming
        assert await driver == "succeeded"
        controller.store.close()

    asyncio.run(asyncio.wait_for(main(), 5))


@pytest.mark.parametrize("second_validity", [False, True])
def test_resume_accounts_for_two_failed_member_initializations(
    tmp_path: Path, second_validity: bool
) -> None:
    spec = ScheduleSpec(
        instances=(
            ComponentDecl(
                "world",
                ports={
                    "pop": PortKind.DYNAMIC_INSTANCE_REQUEST,
                    "reply": PortKind.DYNAMIC_INSTANCE_REPLY,
                },
            ),
        ),
        dynamic_instances=(
            DynamicGroup("agents", ComponentDecl(INSTANCE), (), 2, ("world",)),
        ),
    )

    def world(state: object, t: int, timers: Any, inputs: Any):
        outputs = (
            tuple(
                Output("pop", {"kind": "add", "group": "agents", "name": name})
                for name in ("first", "second")
            )
            if timers
            else ()
        )
        return state, Reaction(outputs=outputs)

    scenario = Scenario(
        spec,
        lambda: {"world": Sdk(world, initial=[TimerSet("add", 1)])},
        {"agents": lambda _: Raw([])},
        {},
    )
    pool = pool_for(
        scenario,
        faults=[
            Fault("agents-1", "component_error", operation="initialize"),
            Fault(
                "agents-2",
                "protocol_violation" if second_validity else "component_error",
                operation="initialize",
            ),
            Fault("world", "component_error", operation="capture"),
        ],
    )

    async def main() -> None:
        controller = await start_scenario(tmp_path, scenario, pool, snapshot={"world"})
        hold = await controller.run_until_held()
        assert hold is not None and hold.instance == "agents-1"
        if second_validity:
            with pytest.raises(RunControlRefused) as capture:
                await controller.checkpoint()
            assert capture.value.refusal.code == "capture_failed"
            assert controller.lost == {"world"}
            launches = list(pool.launches)
            with pytest.raises(RunControlRefused) as caught:
                await controller.resume()
            assert caught.value.refusal.code == "hold_not_resumable"
            assert caught.value.refusal.refusal_class is RefusalClass.VALIDITY
            assert "agents-2" in caught.value.refusal.stopped
            assert pool.launches == launches
            controller.stop()
            assert await controller.run() == "stopped"
        else:
            await controller.resume()
            assert await controller.run() == "succeeded"
        controller.store.close()

    asyncio.run(asyncio.wait_for(main(), 30))
    expected = 1 if second_validity else 2
    for name in ("agents-1", "agents-2"):
        assert sum(launch.instance == name for launch in pool.launches) == expected


def test_validity_failed_call_during_another_hold_cannot_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = ScheduleSpec(instances=(ComponentDecl("a"), ComponentDecl("b")))
    scenario = Scenario(
        spec,
        lambda: {
            name: Raw([Result(t_end=1)], [TimerSet("go", 1)]) for name in ("a", "b")
        },
        {},
        {},
    )
    pool = pool_for(
        scenario,
        faults=[Fault("a", "component_error"), Fault("b", "protocol_violation")],
    )

    async def main() -> None:
        controller = await start_scenario(
            tmp_path, scenario, pool, overrides={"a": {"retry": "none"}}
        )
        call = pool.call

        async def fail_b_after_a_holds(host: Any, request: Any, *, tag: str | None):
            if host.launch.instance == "b":
                while controller.hold is None:
                    await asyncio.sleep(0)
            return await call(host, request, tag=tag)

        monkeypatch.setattr(pool, "call", fail_b_after_a_holds)
        hold = await controller.run_until_held()
        assert hold is not None and hold.instance == "a" and hold.resumable
        assert set(controller.open) == {"a", "b"}
        with pytest.raises(RunControlRefused) as caught:
            await controller.resume()
        assert caught.value.refusal.code == "hold_not_resumable"
        assert caught.value.refusal.refusal_class is RefusalClass.VALIDITY
        assert "hold on b" in caught.value.refusal.stopped
        controller.stop()
        assert await controller.run() == "stopped"
        controller.store.close()

    asyncio.run(asyncio.wait_for(main(), 30))
    assert pool.live_calls == {"a": 1, "b": 1}
    assert all(record.record_type != RETRY for record in _records(tmp_path))


def test_pause_of_a_held_or_ended_attempt_is_refused(tmp_path: Path) -> None:
    """Pausing a held or ended attempt returns a refusal for its current state."""
    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario, faults=[Fault(name, "launch_failure", operation="launch")]
    )

    async def main() -> None:
        controller = await start_scenario(tmp_path, scenario, pool)
        assert await controller.run_until_held() is not None
        with pytest.raises(RunControlRefused) as held:
            controller.pause()
        assert held.value.refusal.code == "run_not_running"
        await controller.resume()
        controller.pause()
        controller.pause()  # pausing a paused attempt changes nothing
        await controller.resume()
        await controller.run()
        with pytest.raises(RunControlRefused) as ended:
            controller.pause()
        assert ended.value.refusal.code == "attempt_ended"
        controller.store.close()

    asyncio.run(main())


def test_a_capture_failure_holds(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario, faults=[Fault(name, "component_error", operation="capture")]
    )

    async def main() -> Hold | None:
        controller = await start_scenario(tmp_path, scenario, pool, snapshot=names)
        task = asyncio.create_task(controller.checkpoint())
        held = await controller.run_until_held()
        try:
            await task
        except RunControlRefused as error:
            assert error.refusal.code == "capture_failed"
        else:
            raise AssertionError("the checkpoint was published")
        controller.stop()
        await controller.run()
        controller.store.close()
        return held

    held = asyncio.run(main())
    assert held is not None and held.reason.code == "capture_failed"


def test_resume_after_a_capture_failure_relaunches_the_component(
    tmp_path: Path,
) -> None:
    """The failed component is caught up on resume, not skipped for ever."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario, faults=[Fault(name, "component_error", operation="capture")]
    )

    async def main() -> str:
        controller = await start_scenario(tmp_path, scenario, pool, snapshot=names)
        task = asyncio.create_task(controller.checkpoint())
        held = await controller.run_until_held()
        assert held is not None and held.kind == "capture"
        with pytest.raises(RunControlRefused):
            await task
        await controller.resume()
        state = await asyncio.wait_for(controller.run(), 20)
        controller.store.close()
        return state

    assert asyncio.run(main()) == "succeeded"
    assert stored_trajectory(tmp_path) == reference(scenario)


HOLD_FIELDS = {
    "kind",
    "resumable",
    "instance",
    "failure",
    "reason",
    "log",
    "while_held",
}
"""The one shape of every `run.held` record (S7 7.13)."""


def _hold_shapes(root: Path) -> list[str]:
    holds = [r.payload for r in _records(root) if r.record_type == HOLD]
    for payload in holds:
        assert set(payload) == HOLD_FIELDS, payload
    return [str(payload["kind"]) for payload in holds]


@pytest.mark.parametrize("preset", ["hold", "unattended"])
def test_a_validity_failure_during_capture_is_never_resumed(
    preset: str, tmp_path: Path
) -> None:
    """A protocol violation while captured is a validity failure: under
    `hold` the hold cannot be resumed; under `unattended` the attempt ends at once."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario, faults=[Fault(name, "protocol_violation", operation="capture")]
    )

    async def main() -> tuple[Hold | None, str | None]:
        controller = await start_scenario(
            tmp_path, scenario, pool, preset=preset, snapshot=names, clock=lambda: 0.0
        )
        task = asyncio.create_task(controller.checkpoint())
        held = await asyncio.wait_for(controller.run_until_held(), 20)
        with pytest.raises(RunControlRefused) as error:
            await task
        assert error.value.refusal.refusal_class is RefusalClass.VALIDITY
        if held is not None:
            with pytest.raises(RunControlRefused) as refused:
                await controller.resume()
            assert refused.value.refusal.code == "hold_not_resumable"
            controller.stop()
            await controller.run()
        controller.store.close()
        return held, controller.end_state

    held, state = asyncio.run(main())
    if preset == "hold":
        assert held is not None and not held.resumable
        assert held.reason.refusal_class is RefusalClass.VALIDITY
        assert _hold_shapes(tmp_path) == ["capture"]
    else:
        assert held is None and state == "failed"
        assert _hold_shapes(tmp_path) == ["end"]


def test_a_catch_up_failure_before_a_retry_is_not_resumable(tmp_path: Path) -> None:
    """S10 10.6 item 3 holds on the retry path too."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario,
        faults=[
            Fault(name, "component_error", call=1),
            Fault(name, "component_error", operation="restore"),
        ],
    )

    async def main() -> Hold | None:
        controller = await start_scenario(tmp_path, scenario, pool, snapshot=names)
        await controller.checkpoint()
        held = await asyncio.wait_for(controller.run_until_held(), 20)
        assert held is not None and held.reason.code == "catch_up_failed", held
        with pytest.raises(RunControlRefused) as refused:
            await controller.resume()
        assert refused.value.refusal.code == "hold_not_resumable"
        controller.stop()
        await controller.run()
        controller.store.close()
        return held

    held = asyncio.run(main())
    assert held is not None and not held.resumable
    assert [
        r.payload["phase"] for r in _records(tmp_path) if r.record_type == FAILURE
    ] == [
        "call",
        "catch_up",
    ]


def test_a_catch_up_object_the_framework_could_not_serve_holds_on_its_side(
    tmp_path: Path,
) -> None:
    """S5 5.10.2 item 5: not a `component_error` charged to the
    component and retried; the hold is the framework's and cannot be resumed."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario,
        faults=[
            Fault(name, "component_error", call=1),
            Fault(name, "objects_unavailable", operation="restore"),
        ],
    )

    async def main() -> Hold | None:
        controller = await start_scenario(tmp_path, scenario, pool, snapshot=names)
        await controller.checkpoint()
        held = await asyncio.wait_for(controller.run_until_held(), 20)
        assert held is not None and held.reason.code == "snapshot_unavailable", held
        with pytest.raises(RunControlRefused) as refused:
            await controller.resume()
        assert refused.value.refusal.code == "hold_not_resumable"
        controller.stop()
        await controller.run()
        controller.store.close()
        return held

    held = asyncio.run(main())
    assert held is not None and not held.resumable
    assert held.reason.refusal_class is RefusalClass.ENGINEERING
    # Only the call failed: the unserved object is not a failure of the component.
    assert [
        r.payload["phase"] for r in _records(tmp_path) if r.record_type == FAILURE
    ] == ["call"]


def test_an_unattended_hold_does_not_expire_while_a_resume_relaunches(
    tmp_path: Path,
) -> None:
    """The deadline passes while `resume` relaunches a component; the
    resume finishes, nothing expires, and the run completes."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario, faults=[Fault(name, "component_error", operation="capture")]
    )
    clock = [0.0]

    async def main() -> str:
        controller = await start_scenario(
            tmp_path,
            scenario,
            pool,
            preset="unattended",
            hold_timeout=5.0,
            snapshot=names,
            clock=lambda: clock[0],
        )
        driver = asyncio.create_task(controller.run())
        await asyncio.sleep(0)
        with pytest.raises(RunControlRefused):
            await controller.checkpoint()
        assert controller.hold is not None and controller.hold.kind == "capture"
        gate = asyncio.Event()
        launch = pool.launch

        async def slow(*args: Any) -> Any:
            await gate.wait()
            return await launch(*args)

        setattr(pool, "launch", slow)  # noqa: B010
        resuming = asyncio.create_task(controller.resume())
        for _ in range(20):
            await asyncio.sleep(0)
        clock[0] = 1000.0
        controller._wake.set()
        for _ in range(50):
            await asyncio.sleep(0)
        assert not driver.done()
        gate.set()
        await resuming
        state = await asyncio.wait_for(driver, 20)
        controller.store.close()
        return state

    assert asyncio.run(main()) == "succeeded"
    types = [r.record_type for r in _records(tmp_path)]
    assert HOLD_EXPIRED not in types and RESUMED in types
    assert stored_trajectory(tmp_path) == reference(scenario)


def test_every_run_hold_record_has_one_shape(tmp_path: Path) -> None:
    """An abandoned hold is a `run.held` of the same shape."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = scenario.spec.instances[0].name
    pool = pool_for(scenario, faults=[Fault(name, "component_error", call=2)])

    async def main() -> str | None:
        controller = await start_scenario(
            tmp_path,
            scenario,
            pool,
            snapshot=names,
            overrides={name: {"retry": "none"}},
        )
        held = await asyncio.wait_for(controller.run_until_held(), 20)
        assert held is not None
        controller.abandon()
        await controller.run()
        controller.store.close()
        return controller.end_state

    assert asyncio.run(main()) == "failed"
    assert _hold_shapes(tmp_path) == ["failure", "abandoned"]
    end: Any = [r.payload for r in _records(tmp_path) if r.record_type == RUN_ENDED][-1]
    assert end["ends"][0]["outcome"] == "hold_abandoned"


def test_a_scheduled_checkpoint_survives_a_capture_failure(tmp_path: Path) -> None:
    """The scheduled time stays pending and is published after the resume."""
    base = FAMILIES["graph"](1)
    spec = replace(base.spec, checkpoints=(3,))
    scenario = replace(base, spec=spec)
    names = {d.name for d in spec.instances}
    name = spec.instances[0].name
    pool = pool_for(
        scenario, faults=[Fault(name, "component_error", operation="capture")]
    )

    async def main() -> str:
        controller = await start_scenario(tmp_path, scenario, pool, snapshot=names)
        held = await controller.run_until_held()
        assert held is not None and held.kind == "capture"
        await controller.resume()
        state = await asyncio.wait_for(controller.run(), 20)
        controller.store.close()
        return state

    assert asyncio.run(main()) == "succeeded"
    with RunStore(tmp_path, read_only=True) as store:
        published = [
            r.payload
            for _, r in store.read("R:attempt-1")
            if r.record_type == "run.checkpoint_published"
        ]
    assert any(p.get("kind") == "scheduled" for p in published), published


@pytest.mark.parametrize("resume", [False, True])
def test_unattended_scheduled_checkpoint_holds_an_idle_run(
    tmp_path: Path, resume: bool
) -> None:
    spec = ScheduleSpec(instances=(ComponentDecl("world"),), checkpoints=(3,))
    scenario = Scenario(
        spec, lambda: {"world": Sdk(lambda state, *_: (state, Reaction()))}, {}, {}
    )
    pool = pool_for(
        scenario, faults=[Fault("world", "component_error", operation="capture")]
    )
    clock = [0.0]

    async def main() -> None:
        controller = await start_scenario(
            tmp_path,
            scenario,
            pool,
            preset="unattended",
            snapshot={"world"},
            hold_timeout=5.0,
            clock=lambda: clock[0],
        )
        held = asyncio.Event()
        driver = asyncio.create_task(controller.run_until_held(lambda _: held.set()))
        await held.wait()
        assert controller.inspect().state == "held"
        assert controller.end_state is None
        if resume:
            await controller.resume()
        else:
            clock[0] = 5.0
            controller._wake.set()
        await driver
        assert controller.end_state == ("succeeded" if resume else "failed")
        controller.store.close()

    asyncio.run(asyncio.wait_for(main(), 5))
    records = _records(tmp_path)
    assert [
        r.payload["kind"]
        for r in records
        if r.record_type == "run.checkpoint_published"
    ] == ["scheduled" if resume else "failure_boundary"]
    assert any(r.record_type == HOLD_EXPIRED for r in records) is not resume


def test_digest_recording_cannot_be_caught_up(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name
    pool = pool_for(scenario, faults=[Fault(name, "component_error", call=3)])

    async def main() -> Hold | None:
        controller = await start_scenario(tmp_path, scenario, pool, recording="digest")
        held = await controller.run_until_held()
        controller.stop()
        await controller.run()
        controller.store.close()
        return held

    held = asyncio.run(main())
    assert held is not None
    assert held.reason.code == "catch_up_preconditions_failed"
    assert held.reason.fix == "enable full recording"
    # The digest journal still folds (values compare by digest).
    with RunStore(tmp_path, read_only=True) as store:
        run_trajectory(store)
        commit = next(
            r for _, r in store.read("R:attempt-1") if r.record_type == COMMIT
        )
        result: Any = commit.payload["result"]
        outputs = result["outputs"]
        assert (
            all("value_digest" in o and "value" not in o for o in outputs)
            or not outputs
        )


def test_an_evaluator_is_never_started_as_a_host(tmp_path: Path) -> None:
    """Planning refuses evaluators in a run; the controller refuses them too."""
    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[-1].name

    async def main() -> None:
        with pytest.raises(RunControlRefused) as refused:
            await start_scenario(
                tmp_path,
                scenario,
                pool_for(scenario),
                overrides={name: {"category": "evaluator"}},
            )
        assert refused.value.refusal.code == "evaluator_in_run"

    asyncio.run(main())


def test_catch_up_calls_reuse_journaled_ids_and_are_labelled(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name
    pool = pool_for(scenario, faults=[Fault(name, "host_lost", call=4)])

    async def main() -> None:
        controller = await start_scenario(tmp_path, scenario, pool)
        await controller.run()
        controller.store.close()

    asyncio.run(main())
    labelled = [
        (execution, role) for n, execution, role in pool.calls if n == name and role
    ]
    live = {execution for n, execution, role in pool.calls if n == name and not role}
    assert labelled and all(role == "caught_up" for _, role in labelled)
    assert {execution for execution, _ in labelled} <= live
    finished = [
        r
        for r in _records(tmp_path)
        if r.record_type == CATCH_UP and r.payload["phase"] == "finished"
    ]
    assert finished[0].payload["executions"] == [e for e, _ in labelled]


def test_unchanged_entries_resolve_against_the_baseline() -> None:
    entry = JsonEntry({"x": 1})
    baseline = {"state": entry}
    assert resolve({"state": UnchangedEntry(entry_id(entry))}, baseline) == baseline
    for bad in (
        {"state": UnchangedEntry("sha256:" + "0" * 64)},
        {"other": UnchangedEntry(entry_id(entry))},
    ):
        try:
            resolve(bad, baseline)
        except SnapshotViolation:
            continue
        raise AssertionError("an unchanged entry without its baseline was accepted")


def test_unchanged_snapshots_are_stored_once(tmp_path: Path) -> None:
    """Captures of an unchanged component reuse the stored snapshot."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}

    async def main() -> list[Any]:
        controller = await start_scenario(
            tmp_path, scenario, pool_for(scenario), snapshot=names
        )
        first = await controller.checkpoint()
        second = await controller.checkpoint()
        await controller.run()
        controller.store.close()
        return [first, second]

    first, second = asyncio.run(main())
    for name in names:
        a = first.checkpoint.components[name]
        b = second.checkpoint.components[name]
        assert a.snapshot == b.snapshot and a.entries == b.entries
    assert first.content_digest != second.content_digest


def _unused() -> object:
    return replace


def test_scheduled_framework_events_can_run_while_paused(tmp_path):
    spec = ScheduleSpec(instances=(ComponentDecl("world"),), checkpoints=(3,))
    scenario = Scenario(
        spec, lambda: {"world": Sdk(lambda state, *_: (state, Reaction()))}, {}, {}
    )

    async def main():
        controller = await start_scenario(
            tmp_path, scenario, pool_for(scenario), snapshot={"world"}
        )
        try:
            controller.pause()
            await controller._advance_framework()
            assert any(
                record.record_type == "run.checkpoint_published"
                for _, record in controller.store.read(controller.attempt_id)
            )
            await controller.resume()
            assert await controller.run() == "succeeded"
        finally:
            controller.store.close()

    asyncio.run(asyncio.wait_for(main(), 5))
    assert any(r.record_type == "run.checkpoint_published" for r in _records(tmp_path))


@pytest.mark.parametrize(
    ("overrides", "uncertain", "reason"),
    [
        ({"deterministic": False}, False, "not deterministic"),
        ({"unmediated": True}, False, "unmediated external access"),
        ({}, True, "an operation of uncertain outcome"),
    ],
)
def test_resume_after_failed_capture_respects_catch_up_exclusions(
    tmp_path, overrides, uncertain, reason
):
    spec = ScheduleSpec(instances=(ComponentDecl("world"),), checkpoints=(3,))
    scenario = Scenario(
        spec, lambda: {"world": Sdk(lambda state, *_: (state, Reaction()))}, {}, {}
    )
    pool = pool_for(
        scenario,
        faults=[Fault("world", operation="capture", uncertain=uncertain)],
    )

    async def main():
        controller = await start_scenario(
            tmp_path, scenario, pool, snapshot={"world"}, overrides={"world": overrides}
        )
        try:
            hold = await controller.run_until_held()
            assert hold is not None and hold.kind == "capture"
            assert controller.lost == {"world"}
            launches = list(pool.launches)
            with pytest.raises(RunControlRefused) as refused:
                await controller.resume()
            assert refused.value.refusal.code == "hold_not_resumable"
            assert reason in refused.value.refusal.why
            assert pool.launches == launches
            assert controller.hold is hold
        finally:
            controller.store.close()

    asyncio.run(asyncio.wait_for(main(), 5))
