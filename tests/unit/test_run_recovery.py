"""Failure handling in the run controller (S10 10.3-10.6, S7 7.13).

- the recovery matrix: each failure class under each preset, with and without
  retry eligibility: the outcome, the hold reason and fix, and the tags;
- catch-up determinism: random failures injected into random scheduler
  scenarios are recovered by C2 catch-up and retry, and the final trajectory
  equals the failure-free one; a nondeterministic component makes the replay
  diverge, and is flagged as not deterministic;
- the failure record precedes every recovery step;
- holds: resume retries, a validity hold cannot be resumed, the `unattended`
  hold timeout ends the attempt with a failure-boundary checkpoint.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt import trajectory_stream
from awere.attempt.controller import RunController
from awere.attempt.history import run_trajectory
from awere.attempt.policy import InstancePolicy, RunPolicy
from awere.attempt.records import (
    CATCH_UP,
    CHECKPOINT_PUBLISHED,
    FAILURE,
    HOLD,
    HOLD_EXPIRED,
    REJECTED,
    RETRY,
    STOP,
    Record,
)
from awere.attempt.recovery import Action, Observed, Phase, decide
from awere.attempt.store import RunStore
from awere.attempt.values import Hold, RunControlRefused
from awere.base.refusal import RefusalClass
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    Output,
    Result,
    ScheduleSpec,
    TimerSet,
)
from tests.support.run_fakes import Fault
from tests.support.run_runs import (
    pool_for,
    reference,
    scheduler_harness,
    start_scenario,
    stored_trajectory,
)
from tests.support.schedule_harness import Raw
from tests.unit.test_run_restore import _restore
from tests.unit.test_sched_properties import FAMILIES, Scenario, graph_scenario
from tests.unit.test_trajectory_stream import _same_as_held

CLASSES = (
    "component_error",
    "watchdog_timeout",
    "host_lost",
    "launch_failure",
    "protocol_violation",
)

pytestmark = pytest.mark.usefixtures(scheduler_harness.__name__)


def _records(root: Path, attempt: str = "R:attempt-1") -> list[Record]:
    with RunStore(root, read_only=True) as store:
        return [record for _, record in store.read(attempt)]


# The recovery matrix (pure) -----------------------------------------------------------


RETRYABLE = InstancePolicy(retry="single_step", deterministic=True)
"""A component that declares itself deterministic and keeps the retry default."""


def _run_policy(preset: str) -> RunPolicy:
    return RunPolicy(instances={"c": RETRYABLE}, failure_preset=preset)


ELIGIBILITY = {
    "eligible": {},
    "not_deterministic": {"deterministic": False},
    "unmediated": {"unmediated": True},
    "retry_none": {"retry": "none"},
}


@pytest.mark.parametrize("preset", ["hold", "unattended", "strict"])
@pytest.mark.parametrize("failure_class", CLASSES)
@pytest.mark.parametrize("eligibility", sorted(ELIGIBILITY))
def test_recovery_matrix(preset: str, failure_class: str, eligibility: str) -> None:
    run = _run_policy(preset)
    policy = replace(RETRYABLE, **ELIGIBILITY[eligibility])  # type: ignore[arg-type]
    validity = failure_class == "protocol_violation"
    failure = Observed(
        "c", failure_class, Phase.CALL, validity, execution="R:attempt-1:exec:c:1.0"
    )
    decision = decide(run, policy, failure, retries=0)
    reason = decision.reason
    assert reason.stopped and reason.why and reason.fix
    assert reason.refusal_class is (
        RefusalClass.VALIDITY if validity else RefusalClass.ENGINEERING
    )
    if preset == "strict":
        assert decision.action is Action.END
        return
    retryable = eligibility == "eligible" and not validity
    if retryable:
        assert decision.action is Action.RETRY
        assert decision.retry == 1
        # Up to 3 retries with doubling backoff, then no more.
        assert [
            decide(run, policy, failure, retries=k, backoff_base=1.0).backoff
            for k in range(3)
        ] == [1.0, 2.0, 4.0]
        exhausted = decide(run, policy, failure, retries=3)
        assert (
            exhausted.action is Action.HOLD
            and exhausted.reason.code == "retries_exhausted"
        )
        return
    if preset == "unattended" and validity:
        assert decision.action is Action.END
        return
    assert decision.action is Action.HOLD
    blocked = eligibility in ("not_deterministic", "unmediated")
    code = (
        "validity_failure"
        if validity
        else "catch_up_unavailable"
        if blocked
        else "call_not_retried"
    )
    assert decision.reason.code == code
    assert decision.resumable is (not validity and not blocked)
    if preset == "unattended":
        assert decision.hold_timeout == 900.0
    else:
        assert decision.hold_timeout is None


def test_uncertain_operations_and_catch_up_failures() -> None:
    run = _run_policy("hold")
    uncertain = Observed("c", "component_error", Phase.CALL, uncertain=True)
    assert decide(run, RETRYABLE, uncertain).action is Action.HOLD
    assert "uncertain" in decide(run, RETRYABLE, uncertain).reason.why
    during = Observed("c", "host_lost", Phase.CATCH_UP)
    assert decide(run, RETRYABLE, during).reason.code == "catch_up_failed"
    call_not_retried = Observed("c", "component_error", Phase.CALL, retryable=False)
    assert decide(run, RETRYABLE, call_not_retried).action is Action.HOLD
    reality = RunPolicy(
        instances={"c": RETRYABLE},
        failure_preset="unattended",
        reality_bound=True,
    )
    decision = decide(
        reality,
        replace(RETRYABLE, retry="none"),
        Observed("c", "host_lost", Phase.CALL),
    )
    assert decision.action is Action.HOLD and decision.hold_timeout == 0.0


ASKS_AGAIN = "a request was sent and its answer never arrived"


@pytest.mark.parametrize("preset", ["hold", "unattended", "strict"])
def test_a_call_that_a_retry_would_send_again_is_not_retried(preset: str) -> None:
    """S10 10.5 item 3: whatever the route's `side_effects`, a retry would ask again,
    so none is made; the hold names the fact and stays resumable, unless the request
    is uncertain on a route with side effects. `strict` never retries."""
    run = _run_policy(preset)
    failure = Observed("c", "host_lost", Phase.CALL, repeats=ASKS_AGAIN)
    decision = decide(run, RETRYABLE, failure)
    if preset == "strict":
        assert decision.action is Action.END
        return
    assert decision.action is Action.HOLD and decision.resumable
    assert decision.reason.code == "call_not_retried"
    assert f"{ASKS_AGAIN}; a retry would ask again" in decision.reason.why
    uncertain = replace(failure, uncertain=True)
    decision = decide(run, RETRYABLE, uncertain)
    assert decision.reason.code == "catch_up_unavailable"
    assert not decision.resumable


# Recovery in runs ------------------------------------------------------------------------


def _first(scenario) -> str:  # noqa: ANN001
    return scenario.spec.instances[0].name


def _drive(root: Path, scenario, pool, **options) -> RunController:  # noqa: ANN001
    async def main() -> RunController:
        controller = await start_scenario(root, scenario, pool, **options)
        await controller.run()
        controller.store.close()
        return controller

    return asyncio.run(main())


@pytest.mark.parametrize(
    "kind",
    [
        "component_error",
        "host_lost",
        "hang",
        "overrun",
        "protocol_violation",
        "bad_result",
    ],
)
@pytest.mark.parametrize("preset", ["hold", "unattended", "strict"])
def test_failure_classes_in_runs(kind: str, preset: str, tmp_path: Path) -> None:
    """Each class under each preset: the failure record first, then the outcome."""
    scenario = FAMILIES["graph"](1)
    name = _first(scenario)
    pool = pool_for(scenario, seed=2, faults=[Fault(name, kind, call=3)])

    async def main() -> RunController:
        # The limit only has to end the one hang, and no healthy call may reach it.
        controller = await start_scenario(
            tmp_path, scenario, pool, preset=preset, watchdog=3.0, hold_timeout=0.0
        )
        held = await controller.run_until_held()
        if held is not None and preset == "hold":
            assert held.reason.stopped and held.reason.fix
            controller.stop()
            await controller.run()
        elif held is not None:
            await controller.run()
        controller.store.close()
        return controller

    controller = asyncio.run(main())
    records = _records(tmp_path)
    types = [r.record_type for r in records]
    assert FAILURE in types
    failure = next(r for r in records if r.record_type == FAILURE)
    expected_class = {
        "hang": "watchdog_timeout",
        "overrun": "watchdog_timeout",
        "bad_result": "protocol_violation",
    }.get(kind, kind)
    assert failure.payload["class"] == expected_class
    first_failure = types.index(FAILURE)
    for later in (RETRY, CATCH_UP, HOLD):
        if later in types:
            assert types.index(later) > first_failure
    validity = expected_class == "protocol_violation"
    if preset == "strict":
        assert controller._result == "failed" and RETRY not in types
    elif validity:
        assert RETRY not in types
        assert controller._result == ("stopped" if preset == "hold" else "failed")
        status = controller.inspect()
        assert status.violations.get(name) == 1
    else:
        assert RETRY in types
        assert controller._result == "succeeded"
        retry = next(r for r in records if r.record_type == RETRY)
        assert str(retry.payload["execution"]).endswith("/retry-1")
        assert retry.payload["failure"] == failure.payload["failure"]
        assert stored_trajectory(tmp_path) == reference(scenario)
        with RunStore(tmp_path, read_only=True) as store:
            run: Any = store.run()[1]
            assert run["retried_executions"] == 1
            assert "includes 1 retried executions" in run["tags"]


def test_retries_are_exhausted_after_three(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    name = _first(scenario)
    pool = pool_for(
        scenario, faults=[Fault(name, "component_error", call=None, times=10)]
    )

    async def main() -> RunController:
        controller = await start_scenario(tmp_path, scenario, pool)
        held = await controller.run_until_held()
        assert held is not None and held.reason.code == "retries_exhausted"
        controller.stop()
        await controller.run()
        controller.store.close()
        return controller

    asyncio.run(main())
    records = _records(tmp_path)
    retries = [r.payload["execution"] for r in records if r.record_type == RETRY]
    assert [str(e).rpartition("/")[2] for e in retries] == [
        "retry-1",
        "retry-2",
        "retry-3",
    ]
    assert sum(1 for r in records if r.record_type == FAILURE) == 4


EXEC_NAMES = (
    ["c0-exec", "c1-exec", "c2-exec", "c3-exec"],
    ["tool-exec", "code_exec", "sandbox-exec"],
)


BOUNDARY_CASES = [pytest.param(family, None, id=family) for family in sorted(FAMILIES)]
BOUNDARY_CASES += [pytest.param("graph", names, id=names[0]) for names in EXEC_NAMES]


@pytest.mark.parametrize("call", range(1, 6))
@pytest.mark.parametrize(("family", "names"), BOUNDARY_CASES)
def test_a_failure_boundary_end_keeps_each_record_once(
    family: str,
    names: list[str] | None,
    call: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run stopped while a failed call is held ends without that call: the
    trajectory lists every output once and has no batch of the open call, whichever
    record came last. The streamed trajectory matches, including for instance names
    ending in `exec`, because calls and batches are matched by their IDs."""
    monkeypatch.setattr(trajectory_stream, "DRAIN_EVERY", 2)
    scenario = graph_scenario(1, names) if names else FAMILIES[family](1)
    name = _first(scenario)
    pool = pool_for(scenario, faults=[Fault(name, "component_error", call=call)])

    async def main() -> Hold | None:
        controller = await start_scenario(
            tmp_path, scenario, pool, overrides={name: {"retry": "none"}}
        )
        held = await controller.run_until_held()
        if held is not None:
            controller.stop()
            await controller.run()
        controller.store.close()
        return held

    assert asyncio.run(main()) is not None
    stop = next(r for r in _records(tmp_path) if r.record_type == STOP)
    excluded = cast(list[str], stop.payload["excluded"])
    # The batch ids of the open calls: the wire id without its attempt.
    left_out = {e.removeprefix("R:attempt-1:") for e in excluded}
    assert left_out and all(e.startswith("exec:") for e in left_out)
    with RunStore(tmp_path, read_only=True) as store:
        held = run_trajectory(store)
        keys = [output.key() for output in held.outputs]
        assert len(keys) == len(set(keys))
        executions = {b.execution for b in held.batches}
        assert not executions & left_out
        _same_as_held(store)


@pytest.mark.parametrize(
    "override",
    [
        {"deterministic": False},
        {"unmediated": True},
        {"retry": "none"},
    ],
)
def test_no_retry_holds_and_resume_retries(override: dict, tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    name = _first(scenario)
    pool = pool_for(scenario, faults=[Fault(name, "component_error", call=2)])

    async def main() -> RunController:
        controller = await start_scenario(
            tmp_path, scenario, pool, overrides={name: override}
        )
        held = await controller.run_until_held()
        assert held is not None
        if override.get("deterministic") is False or override.get("unmediated"):
            # No automatic catch-up path: recovery needs restore or derive.
            assert held.reason.code == "catch_up_unavailable"
            assert held.reason.fix == "restore from a checkpoint, or derive"
            with pytest.raises(RunControlRefused):
                await controller.resume()
            controller.stop()
        else:
            assert held.reason.code == "call_not_retried"
            await controller.resume()
        await controller.run()
        controller.store.close()
        return controller

    controller = asyncio.run(main())
    if controller._result == "succeeded":
        assert stored_trajectory(tmp_path) == reference(scenario)


@pytest.mark.parametrize("network", [False, True])
def test_a_crash_is_retried_unless_a_retry_would_ask_again(
    tmp_path: Path, network: bool
) -> None:
    """A crash with no request sent is retried for any deterministic component (no
    role exempts one); one whose retry would ask again holds (S10 10.5 item 3)."""
    scenario = FAMILIES["graph"](1)
    name = _first(scenario)
    fault = Fault(name, call=2, repeats=ASKS_AGAIN if network else "")
    pool = pool_for(scenario, faults=[fault])

    async def main() -> str | None:
        controller = await start_scenario(tmp_path, scenario, pool)
        held = await controller.run_until_held()
        why = None if held is None else held.reason.why
        if held is not None:
            controller.stop()
        await controller.run()
        controller.store.close()
        return why

    why = asyncio.run(main())
    records = _records(tmp_path)
    failures = [r.payload for r in records if r.record_type == "run.failed"]
    assert [f["repeats"] for f in failures] == [network]
    retried = [r for r in records if r.record_type == RETRY]
    if network:
        assert not retried and why is not None and ASKS_AGAIN in why
    else:
        assert len(retried) == 1 and why is None
        assert stored_trajectory(tmp_path) == reference(scenario)


def test_uncertain_outcome_is_not_retried(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    name = _first(scenario)
    pool = pool_for(
        scenario, faults=[Fault(name, "component_error", call=2, uncertain=True)]
    )

    async def main() -> None:
        controller = await start_scenario(tmp_path, scenario, pool)
        held = await controller.run_until_held()
        assert held is not None and "uncertain" in held.reason.why
        controller.stop()
        await controller.run()
        controller.store.close()

    asyncio.run(main())
    assert RETRY not in [r.record_type for r in _records(tmp_path)]


def test_a_validity_hold_cannot_be_resumed(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    name = _first(scenario)
    pool = pool_for(scenario, faults=[Fault(name, "bad_result", call=2)])

    async def main() -> None:
        controller = await start_scenario(tmp_path, scenario, pool)
        held = await controller.run_until_held()
        assert held is not None and held.reason.refusal_class is RefusalClass.VALIDITY
        with pytest.raises(RunControlRefused) as error:
            await controller.resume()
        assert error.value.refusal.fix
        controller.stop()
        assert await controller.run() == "stopped"
        controller.store.close()

    asyncio.run(main())


def test_unattended_hold_times_out_with_a_failure_boundary_checkpoint(
    tmp_path: Path,
) -> None:
    scenario = FAMILIES["graph"](1)
    name = _first(scenario)
    names = {d.name for d in scenario.spec.instances}
    pool = pool_for(scenario, faults=[Fault(name, "component_error", call=3)])
    clock = [0.0]

    async def main() -> str:
        controller = await start_scenario(
            tmp_path,
            scenario,
            pool,
            preset="unattended",
            overrides={name: {"retry": "none"}},
            snapshot=names,
            clock=lambda: clock[0],
        )
        deadlines: list[float | None] = []

        def on_hold(hold: Hold) -> None:
            # A hold with a deadline is not returned: driving goes on until it passes.
            deadlines.append(hold.deadline)
            clock[0] = 901.0

        await controller.run_until_held(on_hold)
        assert deadlines == [900.0]
        state = controller.end_state
        assert state is not None
        controller.store.close()
        return state

    assert asyncio.run(main()) == "failed"
    records = _records(tmp_path)
    types = [r.record_type for r in records]
    assert HOLD_EXPIRED in types
    published = [r for r in records if r.record_type == CHECKPOINT_PUBLISHED]
    assert published and published[-1].payload["kind"] == "failure_boundary"
    assert published[-1].payload["excluded"]
    # The journal folds (the cut leaves out the open calls), as a held trajectory
    # and as the streamed one.
    with RunStore(tmp_path, read_only=True) as store:
        _same_as_held(store)
    # A restore from the boundary makes the open call again: the run is the
    # failure-free one, each record once.
    name = str(published[-1].payload["name"])
    assert _restore(tmp_path, scenario, name, snapshot=names).end_state == "succeeded"
    assert stored_trajectory(tmp_path) == reference(scenario)
    with RunStore(tmp_path, read_only=True) as store:
        _same_as_held(store)


# Catch-up determinism --------------------------------------------------------------------


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_random_failures_recover_to_the_failure_free_trajectory(
    family: str, tmp_path: Path
) -> None:
    """Random failures in random scenarios: catch-up and retry reproduce the run."""
    for seed in range(10):
        scenario = FAMILIES[family](seed)
        expected = reference(scenario)
        rng = random.Random(seed)
        names = [d.name for d in scenario.spec.instances]
        snapshot = {n for n in names if rng.random() < 0.5}
        faults = [
            Fault(
                rng.choice(names),
                rng.choice(["component_error", "host_lost", "overrun"]),
                call=rng.randint(1, 6),
            )
            for _ in range(rng.randint(1, 3))
        ]
        checkpoints = rng.random() < 0.5
        pool = pool_for(scenario, seed=seed, faults=faults)
        root = tmp_path / f"{family}-{seed}"

        async def main() -> RunController:
            controller = await start_scenario(root, scenario, pool, snapshot=snapshot)
            task = asyncio.create_task(controller.run())
            if checkpoints:
                for _ in range(rng.randint(1, 3)):
                    for _ in range(rng.randrange(20)):
                        await asyncio.sleep(0)
                    if controller.state.value == "ended":
                        break
                    try:
                        await controller.checkpoint()
                    except RunControlRefused:
                        break
            await task
            controller.store.close()
            return controller

        controller = asyncio.run(main())
        assert controller._result == "succeeded", (family, seed)
        assert stored_trajectory(root) == expected, (family, seed)


def test_a_nondeterministic_component_diverges_and_is_flagged(tmp_path: Path) -> None:
    for seed in range(20):
        scenario = FAMILIES["graph"](seed)
        name = _first(scenario)
        pool = pool_for(
            scenario,
            faults=[Fault(name, "component_error", call=4)],
            nondeterministic=frozenset({name}),
        )
        root = tmp_path / str(seed)

        async def main() -> tuple[RunController, object]:
            controller = await start_scenario(root, scenario, pool)
            held = await controller.run_until_held()
            if isinstance(held, Hold) and held.kind == "diverged":
                # a divergence is not retried, so `resume` is refused.
                assert held.resumable is False
                with pytest.raises(RunControlRefused) as refused:
                    await controller.resume()
                assert refused.value.refusal.code == "hold_not_resumable"
            if held is not None:
                controller.stop()
            await controller.run()
            controller.store.close()
            return controller, held

        controller, held = asyncio.run(main())
        if not isinstance(held, Hold) or held.kind != "diverged":
            continue  # no output to compare before the failure
        assert held.reason.code == "replay_diverged"
        assert name in controller.not_deterministic
        catch_up = [r for r in _records(root) if r.record_type == CATCH_UP]
        assert catch_up[-1].payload["phase"] == "diverged"
        assert catch_up[-1].payload["tag"] == "caught_up"
        return
    raise AssertionError("no scenario diverged")


def test_a_lookahead_violation_keeps_the_actionable_message_in_the_run(
    tmp_path: Path,
) -> None:
    spec = ScheduleSpec(
        instances=(ComponentDecl("source"), ComponentDecl("worker", lookahead=10)),
        connections=(Connection("source", "out", "worker", "in"),),
        end_time=100,
    )
    scenario = Scenario(
        spec,
        lambda: {
            "source": Raw(
                [Result(t_end=0, outputs=(Output("out", "question"),))],
                [TimerSet("start", 0)],
            ),
            "worker": Raw([Result(t_end=0, outputs=(Output("answer", "too early"),))]),
        },
        {},
        {},
    )

    async def main() -> None:
        controller = await start_scenario(tmp_path, scenario, pool_for(scenario))
        try:
            hold = await controller.run_until_held()
            assert hold is not None and not hold.resumable
            controller.stop()
            await controller.run()
        finally:
            controller.store.close()

    asyncio.run(main())
    records = _records(tmp_path)
    rejected = next(record for record in records if record.record_type == REJECTED)
    failure = next(record for record in records if record.record_type == FAILURE)
    assert rejected.payload["violation"] == "output_below_lower_bound"
    assert failure.payload["class"] == "protocol_violation"
    detail = str(rejected.payload["detail"])
    assert failure.payload["message"] == f"output_below_lower_bound: {detail}"
    assert "ports 'answer' at time 0 ticks" in detail
    assert "lower bound 10 ticks" in detail
    assert "input effective time 0 ticks + declared lookahead 10 ticks" in detail
    assert "pass after= for at least 10 ticks" in detail
    assert "declare a smaller lookahead" in detail


@pytest.mark.parametrize("none", [True, False])
def test_resume_records_operator_reissue(tmp_path: Path, none: bool) -> None:
    scenario = FAMILIES["graph"](1)
    name = _first(scenario)
    pool = pool_for(
        scenario,
        faults=[Fault(name, "component_error", call=None, times=1 if none else 4)],
    )

    async def main() -> None:
        controller = await start_scenario(
            tmp_path,
            scenario,
            pool,
            overrides={name: {"retry": "none"}} if none else {},
        )
        try:
            assert await controller.run_until_held()
            await controller.resume()
            assert await controller.run() == "succeeded"
        finally:
            controller.store.close()

    asyncio.run(main())
    records = _records(tmp_path)
    order: Any = next(
        r.payload["hold"] for r in records if r.record_type == "run.resumed"
    )
    retries = [r.payload for r in records if r.record_type == RETRY]
    assert len(retries) == (1 if none else 4)
    assert list(order["operator_reissues"]) == [retries[-1]["failed"]]


@pytest.mark.parametrize("waiting", [False, True])
def test_resume_at_deadline_latches_expiry(
    tmp_path: Path, waiting: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = FAMILIES["graph"](1)
    name = _first(scenario)
    pool = pool_for(scenario, faults=[Fault(name, "component_error", call=3)])
    clock = [0.0]

    async def main() -> None:
        controller = await start_scenario(
            tmp_path,
            scenario,
            pool,
            preset="unattended",
            overrides={name: {"retry": "none"}},
            clock=lambda: clock[0],
        )
        try:
            await controller._drive(lambda: controller.hold is not None)
            clock[0] = 900.0
            if waiting:
                # The driver is draining work. Once expired, the deadline must
                # no longer cause zero-timeout polling.
                async def wait(
                    *args: object, timeout: float | None, **kwargs: object
                ) -> tuple[set[Any], set[Any]]:
                    assert timeout is None
                    return set(), set()

                with monkeypatch.context() as patch:
                    patch.setattr(asyncio, "wait", wait)
                    await controller._wait(None)
                clock[0] = 899.0
            with pytest.raises(RunControlRefused, match="expired"):
                await controller.resume()
            clock[0] = 899.0
            assert await controller.run() == "failed"
        finally:
            controller.store.close()

    asyncio.run(main())
    types = [r.record_type for r in _records(tmp_path)]
    assert HOLD_EXPIRED in types and RETRY not in types and "run.resumed" not in types


def test_recovery_reasons_describe_an_unresolved_effect() -> None:
    from awere.attempt.controller import _repeats
    from awere.attempt.hosts import HostFailure
    from awere.attempt.recovery import no_catch_up_reasons
    from awere.network.attempt import Fenced

    failure = HostFailure("component_error", "after receiving a complete 503")
    _repeats(failure, Fenced(uncertain=1, unanswered=1))
    assert failure.uncertain
    assert failure.repeats == "a request was sent and its outcome is unresolved"
    observed = Observed("a", failure.failure_class, Phase.CALL, uncertain=True)
    reasons = no_catch_up_reasons(RETRYABLE, uncertain=observed.uncertain)
    assert len(reasons) == 1
    assert "request with side effects whose outcome is unresolved" in reasons[0]


@pytest.mark.parametrize(
    ("overrides", "uncertain"),
    [({"deterministic": False}, False), ({"unmediated": True}, False), ({}, True)],
)
def test_failure_boundary_refuses_unsafe_catch_up(tmp_path, overrides, uncertain):
    scenario = FAMILIES["graph"](1)
    name = _first(scenario)
    pool = pool_for(
        scenario, faults=[Fault(name, "component_error", call=3, uncertain=uncertain)]
    )
    clock = [0.0]

    async def main():
        controller = await start_scenario(
            tmp_path,
            scenario,
            pool,
            preset="unattended",
            clock=lambda: clock[0],
            snapshot={d.name for d in scenario.spec.instances},
            overrides={name: {"retry": "none", **overrides}},
        )
        try:
            await controller.run_until_held(lambda _: clock.__setitem__(0, 901.0))
            assert controller.end_state == "failed"
        finally:
            controller.store.close()

    asyncio.run(asyncio.wait_for(main(), 5))
    records = _records(tmp_path)
    assert not any(r.record_type == CATCH_UP for r in records)
    assert any(
        r.record_type == HOLD and r.payload["kind"] == "boundary_refused"
        for r in records
    )
    assert (
        next(r for r in records if r.record_type == "run.attempt_ended").payload[
            "checkpoint"
        ]
        is None
    )
