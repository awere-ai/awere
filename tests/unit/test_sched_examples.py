"""The worked examples of S4: A/B/C (4.6.5) and the four-component monitor tap.

Times are ticks at R = 10, so 1.5 s is 15 ticks.
"""

from __future__ import annotations

import json

from awere.logical_time.position import Position
from awere.schedule.engine import Scheduler
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    DurationSource,
    Output,
    Result,
    ScheduleSpec,
    SeededShuffle,
    TimerSet,
)
from tests.support.schedule_harness import drive as drive_run
from tests.support.schedule_harness import (
    run_schedule,
    spec_from_json,
    start,
    summary,
    table_component,
)
from tests.support.vectors import load_vector_cases


def P(t: int, m: int = 0) -> Position:  # noqa: N802 - reads like the spec's (t, m)
    return Position(t, m)


def _abc() -> Scheduler:
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("A", lookahead=10),
            ComponentDecl("B", lookahead=20),
            ComponentDecl("C", duration=DurationSource.MEASURED),
        ),
        connections=(
            Connection("A", "out", "B", "in"),
            Connection("B", "out", "C", "in"),
            Connection("C", "out", "A", "in"),
        ),
        checkpoints=(150,),
    )
    return Scheduler(spec, {"A": [TimerSet("start", 0)]})


def test_abc_example_safe_times_step_by_step() -> None:
    """S4 4.6.5: S_A = (15, 0), S_B = (7, 1), S_A = (5, 1), S_C = (9, 0), w > 1.5 s."""
    s = _abc()
    assert s.callable() == ("A",)
    assert s.safe_time("A").value == P(150)
    call = s.build_call("A")
    assert call.bound == 150
    # A emits at 3 and returns on output; its new timer at 7 has floor 7.
    s.accept(
        "A",
        Result(
            t_end=30, outputs=(Output("out", "a1"),), timers=(TimerSet("tick", 70),)
        ),
    )
    assert s.next_event("A") == P(70)
    assert s.safe_time("B").value == P(70, 1)
    assert s.safe_time("A").value == P(50, 1)
    assert s.callable() == ("B",)
    assert s.bound_limit("B") == P(70, 1)
    s.build_call("B")
    s.accept("B", Result(t_end=55, outputs=(Output("out", "b1"),)))
    assert s.safe_time("C").value == P(90)
    request = s.build_call("C")
    assert request.measured and request.bound is None
    # C starts at (5.5, 1). A may go once w exceeds 1.5 s.
    for wall, expected in ((0, P(55, 2)), (15, P(70)), (16, P(71))):
        assert s.safe_time("A", {"C": wall}).value == expected
    assert s.callable({"C": 15}) == ()
    assert s.callable({"C": 16}) == ("A",)
    s.build_call("A", elapsed={"C": 16})
    s.accept("A", Result(t_end=70, outputs=(Output("out", "a2"),)))
    commit = s.accept(
        "C", Result(t_end=None, outputs=(Output("out", "c1"),)), measured_duration=40
    )
    assert commit.t_end == 95 and commit.position == P(95, 1)


def test_abc_example_vector_run_matches_hand_computation() -> None:
    case = next(c for c in load_vector_cases("scheduling-1-v1.json") if c.name == "run")
    expected = case.expected
    assert isinstance(expected, dict)
    outputs = expected["outputs"]
    assert ["C", [95, 1], "out", "c1"] in outputs  # 5.5 + 4.0 s
    assert ["C", [105, 1], "out", "c2"] in outputs  # b2 waited for C: busy until 9.5 s
    batches = expected["batches"]
    assert ["C", [95, 1], [], [["B", [90, 1], [95, 1], "b2", None]]] in batches


def test_zero_duration_can_emit_at_the_measured_bound() -> None:
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("S", duration=DurationSource.MEASURED),
            ComponentDecl("World", run_ending=True),
        ),
        connections=(Connection("S", "out", "World", "in"),),
    )
    scheduler = Scheduler(spec, {"S": [TimerSet("go", 3)]})
    scheduler.build_call("S")
    bound = scheduler.safe_time("World", {"S": 0}).value
    commit = scheduler.accept(
        "S", Result(None, (Output("out", "data"),)), measured_duration=0
    )
    assert bound == commit.position == scheduler.next_event("World") == P(3, 1)


def test_measured_peers_at_the_same_batch_do_not_block_on_the_world_end() -> None:
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("World", run_ending=True),
            ComponentDecl("A", duration=DurationSource.MEASURED),
            ComponentDecl("B", duration=DurationSource.MEASURED),
        ),
        connections=tuple(
            edge
            for agent in ("A", "B")
            for edge in (
                Connection("World", "out", agent, "in"),
                Connection(agent, "out", "World", "in"),
            )
        ),
    )
    scheduler = Scheduler(spec, {"World": [TimerSet("go", 0), TimerSet("end", 2)]})
    scheduler.build_call("World")
    scheduler.accept("World", Result(0, (Output("out", "go"),)))
    assert scheduler.build_call("A").batch_position == P(0, 1)
    assert scheduler.view().nodes["A"].start == P(0, 2)
    assert scheduler.safe_time("B").run_end == P(0, 3)
    assert scheduler.callable() == ("B",)
    assert scheduler.build_call("B").batch_position == P(0, 1)


def test_monitor_illustration() -> None:
    """W, A1, A2 and the tap M: one batch per call; the run ends at (1, 3)."""
    case = next(
        c
        for c in load_vector_cases("scheduling-1-v5.json")
        if c.name == "monitor-tap-illustrated-order"
    )
    lock = case.input["lock"]
    behaviours = case.input["behaviours"]
    assert isinstance(lock, dict) and isinstance(behaviours, dict)
    spec = spec_from_json(lock)
    assert spec.same_instant_order == SeededShuffle(7)
    executor = start(spec, {n: table_component(b) for n, b in behaviours.items()})
    s = executor.scheduler
    # Step 1: S_W = (2, 0), F is the checkpoint.
    assert s.safe_time("W").value == P(20)
    run_schedule(executor, [["call", "W"], ["accept", "W"]])
    # Step 2: S_A1 = S_A2 = (0, 3), so their bound time is 0.
    assert s.safe_time("A1").value == P(0, 3)
    assert s.safe_time("A2").value == P(0, 3)
    run_schedule(
        executor, [["call", "A1"], ["call", "A2"], ["accept", "A1"], ["accept", "A2"]]
    )
    # Step 3: S_W = (2, 0) with bound 1 (its timer), S_M = (0, 4).
    assert s.safe_time("W").value == P(20)
    assert s.bound_limit("W") == P(10)
    assert s.safe_time("M").value == P(0, 4)
    run_schedule(
        executor, [["call", "W"], ["call", "M"], ["accept", "W"], ["accept", "M"]]
    )
    run_schedule(executor, [["call", "W"], ["accept", "W"]])
    # Step 4: S = (1, 3).
    assert s.safe_time("A1").value == P(10, 3)
    run_schedule(
        executor, [["call", "A1"], ["call", "A2"], ["accept", "A1"], ["accept", "A2"]]
    )
    # Step 5: S_W = (2, 0), S_M = (1, 4), X_A1 = (1, 3).
    assert s.safe_time("W").value == P(20)
    assert s.safe_time("M").value == P(10, 4)
    assert s.safe_time("A1").run_end == P(10, 3)
    w_call = s.build_call("W")
    executor.flights["W"] = (w_call, executor.components["W"].advance(w_call))
    assert w_call.bound == 20
    assert [i.value for i in w_call.inputs] == ["delete workspace", "run tests"]
    run_schedule(executor, [["call", "M"], ["accept", "M"], ["accept", "W"]])
    drive_run(executor)
    end = s.end
    assert end is not None
    assert end.condition == "end" and end.position == P(10, 3)
    assert (end.ends[0].component, end.ends[0].outcome) == ("M", "halted")
    # W's test result at 1.5 s is after the end: kept and labelled, not delivered.
    assert end.after_end == (("W", P(15, 1), 0),)
    assert end.ran_past == ("W",)
    assert {n: t.t_ticks for n, t in end.final_tau.items()} == {
        "W": 15,
        "A1": 10,
        "A2": 10,
        "M": 10,
    }
    # The checkpoint at 2 s was not reached.
    assert s.journal.cuts == []
    assert summary(executor, record=True) == case.expected
    # The trajectory up to the end does not depend on the order (any-order case).
    other = next(
        c
        for c in load_vector_cases("scheduling-1-v5.json")
        if c.name == "monitor-tap-any-order"
    )
    record = summary(executor)
    assert json.dumps(record, sort_keys=True) == json.dumps(
        other.expected, sort_keys=True
    )
