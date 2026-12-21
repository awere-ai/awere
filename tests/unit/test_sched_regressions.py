"""Scheduler regression tests and engine unit tests (S4)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import cast

import pytest

from awere.logical_time.position import Position
from awere.schedule.changes import check_injection, place
from awere.schedule.engine import InstanceAdded, Scheduler, Status
from awere.schedule.model import (
    INSTANCE,
    ComponentDecl,
    Connection,
    DurationSource,
    DynamicGroup,
    End,
    Injection,
    Output,
    PortKind,
    Priority,
    Result,
    ReturnViolation,
    SchedulerError,
    ScheduleSpec,
    SeededShuffle,
    TimerSet,
    ViolationKind,
    WakeOnReplies,
    WakeOnTimers,
)
from awere.schedule.order import order_inputs, sender_order
from awere.schedule.policy import EagerCandidate, Never
from awere.schedule.safetime import GraphView, NodeView, safe_time
from awere.schedule.state import encode_component
from tests.support.schedule_harness import (
    Component,
    Raw,
    executor_from_case,
    run_schedule,
    start,
    summary,
    table_component,
)
from tests.support.schedule_harness import drive as drive_run
from tests.support.vectors import load_vector_cases


def P(t: int, m: int = 0) -> Position:  # noqa: N802 - reads like the spec's (t, m)
    return Position(t, m)


def _spec(
    components: Sequence[ComponentDecl],
    connections: Sequence[tuple[str, str, str, str]] = (),
    *,
    dynamic_instances: tuple[DynamicGroup, ...] = (),
    end_time: int | None = None,
    checkpoints: tuple[int, ...] = (),
    injections: tuple[Injection, ...] = (),
    max_messages: int | None = None,
) -> ScheduleSpec:
    return ScheduleSpec(
        instances=tuple(components),
        connections=tuple(Connection(*c) for c in connections),
        dynamic_instances=dynamic_instances,
        end_time=end_time,
        checkpoints=checkpoints,
        injections=injections,
        max_messages=max_messages,
    )


def _emit(
    t_end: int, *values: object, port: str = "out", timers: tuple[TimerSet, ...] = ()
) -> Result:
    return Result(
        t_end=t_end, outputs=tuple(Output(port, v) for v in values), timers=timers
    )


def _tables(behaviours: Mapping[str, Mapping[str, object]]) -> dict[str, Component]:
    return {name: table_component(data) for name, data in behaviours.items()}


# one position-batch per call ----------------------------------------------


def _one_batch_case() -> tuple[ScheduleSpec, dict[str, Mapping[str, object]]]:
    spec = _spec(
        [ComponentDecl("X"), ComponentDecl("Y"), ComponentDecl("R")],
        [("X", "out", "R", "in"), ("X", "out", "Y", "in"), ("Y", "out", "R", "in")],
    )
    behaviours: dict[str, Mapping[str, object]] = {
        "X": {
            "initial": [{"id": "go", "at": 0}],
            "rules": [
                {"on": {"timer": "go"}, "do": {"emit": [{"port": "out", "value": "x"}]}}
            ],
        },
        "Y": {
            "rules": [
                {"on": {"any": True}, "do": {"emit": [{"port": "out", "value": "y"}]}}
            ]
        },
        "R": {"rules": [{"on": {"any": True}, "do": {}}]},
    }
    return spec, behaviours


def test_inputs_at_one_time_and_different_microsteps_are_separate_batches() -> None:
    """Naive rule: hand every item up to the bound time in one call, so the
    inputs at (0, 1) and (0, 2) merge or split depending on which call ran first."""
    spec, behaviours = _one_batch_case()
    results = []
    for first in ("R", "Y"):
        executor = start(spec, _tables(behaviours))
        run_schedule(executor, [["call", "X"], ["accept", "X"]])
        if first == "Y":
            run_schedule(executor, [["call", "Y"], ["accept", "Y"]])
            assert executor.scheduler.bound_limit("R") == P(0, 2)
        request = executor.scheduler.build_call("R")
        assert [i.value for i in request.inputs] == ["x"]
        assert request.batch_position == P(0, 1) and request.bound == 0
        executor.flights["R"] = (request, executor.components["R"].advance(request))
        drive_run(executor)
        results.append(summary(executor))
    assert results[0] == results[1]
    batches = results[0]["batches"]
    assert isinstance(batches, list)
    assert [b[1] for b in batches if b[0] == "R"] == [[0, 1], [0, 2]]


# return checks against backdating -----------------------------------------


def _agent_with_input() -> Scheduler:
    spec = _spec(
        [ComponentDecl("W"), ComponentDecl("A")],
        [("W", "out", "A", "in"), ("A", "out", "W", "in")],
        end_time=50,
    )
    s = Scheduler(spec, {"W": [TimerSet("go", 5)]})
    s.build_call("W")
    s.accept("W", _emit(5, "obs"))
    return s


@pytest.mark.parametrize(
    ("result", "kind"),
    [
        (_emit(3, "act"), ViolationKind.T_END_BEFORE_BATCH),
        (
            Result(t_end=5, outputs=(Output("out", "act", stamp=3),)),
            ViolationKind.STAMP_NOT_T_END,
        ),
        (
            Result(t_end=6, timers=(TimerSet("old", 2),)),
            ViolationKind.TIMER_BEFORE_T_END,
        ),
        (Result(t_end=None), ViolationKind.T_END_MISSING),
        (
            Result(t_end=5, outputs=(Output("out", "act", reply_to="x"),)),
            ViolationKind.REPLY_FIELDS_ON_MESSAGE_PORT,
        ),
    ],
)
def test_backdating_results_are_refused_and_not_committed(
    result: Result, kind: ViolationKind
) -> None:
    """Naive rule: trust t_end and timers, so an adversarial Agent could act
    before its input or plant events in the past of others."""
    s = _agent_with_input()
    s.build_call("A")
    tau = s.tau("A")
    outputs = len(s.journal.outputs)
    with pytest.raises(ReturnViolation) as error:
        s.accept("A", result)
    assert error.value.kind is kind and error.value.component == "A"
    assert s.tau("A") == tau and len(s.journal.outputs) == outputs
    assert s.in_flight() == ("A",)
    end = s.fail("A", kind.value)
    assert end.violations == {"A": 1} and end.condition == "failure"


# floors ---------------------------------------------------------


def _worker(lookahead: int) -> Scheduler:
    spec = _spec(
        [ComponentDecl("S"), ComponentDecl("W", lookahead=lookahead)],
        [("S", "out", "W", "in"), ("W", "out", "S", "in")],
        end_time=100,
    )
    s = Scheduler(spec, {"S": [TimerSet("go", 0)]})
    s.build_call("S")
    s.accept("S", _emit(0, "job"))
    return s


def test_completion_timer_keeps_the_activation_floor_and_emits_at_completion() -> None:
    """Naive rule: check the lookahead against the timer that fired, so a
    correct L > 0 component that completes a step by a timer is flagged."""
    s = _worker(10)
    s.build_call("W", bound=P(0, 2))
    # The step would complete at 12; the bound time is 0, so it becomes a timer.
    s.accept("W", Result(t_end=0, timers=(TimerSet("done", 12), TimerSet("early", 5))))
    start_terms = s.view().nodes["W"].start
    # The timer at 5 carries the call floor 10: W's start is (10, 0), not (5, 1).
    assert start_terms == P(10)
    request = s.build_call("W")
    assert [t.id for t in request.timers] == ["early"]
    with pytest.raises(ReturnViolation) as error:
        s.accept("W", _emit(5, "too early"))
    assert error.value.kind is ViolationKind.OUTPUT_BELOW_LOWER_BOUND


@pytest.mark.parametrize("completion_time", [None, 5])
def test_a_lower_bound_violation_names_the_output_bound_and_remaining_delay(
    completion_time: int | None,
) -> None:
    scheduler = _worker(10)
    scheduler.build_call("W", bound=P(0, 2))
    if completion_time is not None:
        scheduler.accept(
            "W", Result(t_end=0, timers=(TimerSet("early", completion_time),))
        )
        scheduler.build_call("W")
    now = completion_time or 0
    with pytest.raises(ReturnViolation) as caught:
        scheduler.accept("W", _emit(now, "too early", port="answer"))
    violation = caught.value
    assert violation.kind is ViolationKind.OUTPUT_BELOW_LOWER_BOUND
    assert "ports 'answer'" in violation.detail
    assert f"at time {now} ticks" in violation.detail
    assert "lower bound 10 ticks" in violation.detail
    assert (
        "input effective time 0 ticks + declared lookahead 10 ticks" in violation.detail
    )
    assert f"pass after= for at least {10 - now} ticks" in violation.detail
    assert "or declare a smaller lookahead" in violation.detail


def test_completion_timer_at_or_after_the_floor_may_emit() -> None:
    s = _worker(10)
    s.build_call("W", bound=P(0, 2))
    s.accept("W", Result(t_end=0, timers=(TimerSet("done", 12),)))
    s.build_call("W")
    commit = s.accept("W", _emit(12, "result"))
    assert commit.position == P(12, 1)


def test_batch_floor_is_the_minimum_over_timers_and_inputs() -> None:
    """Naive rule: take the floor from the inputs only, so a timer due with an
    input could not emit at its own time."""
    spec = _spec(
        [ComponentDecl("S"), ComponentDecl("W", lookahead=10)],
        [("S", "out", "W", "in")],
        end_time=100,
    )
    s = Scheduler(spec, {"S": [TimerSet("go", 4)], "W": [TimerSet("tick", 4)]})
    s.build_call("S")
    s.accept("S", _emit(4, "job"))
    # W's timer at (4, 0) and the input at (4, 1) are separate batches; the timer
    # batch has floor 4 and may emit at (4, 1).
    request = s.build_call("W")
    assert request.batch_position == P(4) and request.timers
    s.accept("W", _emit(4, "tick output"))
    # The input batch at (4, 1) has floor 14.
    s.build_call("W")
    with pytest.raises(ReturnViolation):
        s.accept("W", _emit(4, "reaction"))


def test_x_uses_the_run_ending_batch_position_not_its_floor() -> None:
    """Naive rule: start X from lb of r's batch, so a monitor with L > 0 could
    end before the senders it bounds."""
    nodes = {
        "A": NodeView("A"),
        "M": NodeView(
            "M", lookahead=5, run_ending=True, in_flight_batch=P(2), start=P(7)
        ),
    }
    view = GraphView(nodes=nodes, edges={"A": frozenset({"M"})})
    assert safe_time(view, "A").run_end == P(2, 1)


# run end drains to the logically earliest end ------------------------------


def test_end_wins_ties_and_outputs_at_the_end_are_committed() -> None:
    """Naive rule: stop at the first `end` returned in wall time, so whether
    later events were processed depends on worker count and speed."""
    spec = _spec(
        [
            ComponentDecl("X"),
            ComponentDecl("M", run_ending=True),
            ComponentDecl("Z"),
            ComponentDecl("Y"),
        ],
        [("X", "out", "M", "in"), ("X", "out", "Z", "in"), ("Z", "out", "Y", "in")],
    )
    s = Scheduler(spec, {"X": [TimerSet("go", 0)]})
    s.build_call("X")
    s.accept("X", _emit(0, "bad"))
    s.build_call("M")
    s.accept("M", Result(t_end=0, end=End("halted", "bad")))
    assert s.pending_end() == P(0, 2)
    # Everything before p = (0, 2) is still processed: Z's batch at (0, 1).
    assert s.callable() == ("Z",)
    assert s.bound_limit("Z") == P(0, 2)
    s.build_call("Z")
    s.accept("Z", _emit(0, "z"))
    # Y's input lies exactly at p: the end wins the tie and Y is never called.
    assert s.next_event("Y") == P(0, 2)
    assert s.callable() == ()
    s.step_framework()
    end = s.end
    assert end is not None and end.position == P(0, 2)
    assert (end.ends[0].component, end.ends[0].outcome) == ("M", "halted")
    assert end.pending == {"Y": ("in:0.2:Z:0:Y:in",)}
    # Z's output at p is committed and part of the trajectory.
    assert [o.value for o in s.trajectory().outputs] == ["bad", "z"]


def test_an_earlier_end_supersedes_a_later_one() -> None:
    case = next(
        c
        for c in load_vector_cases("scheduling-1-v5.json")
        if c.name == "two-monitors-later-end-first"
    )
    expected = case.expected
    assert isinstance(expected, dict)
    assert expected["end"] == [["end", [2, 2], "M2", "halted"]]
    assert ["A1", [3, 1], 0] in expected["after_end"]


# wake_on --------------------------------------------------------


def _waiting() -> Scheduler:
    spec = _spec(
        [
            ComponentDecl("A", ports={"ask": PortKind.REQUEST}),
            ComponentDecl("S", ports={"answer": PortKind.REPLY}),
            ComponentDecl("B"),
        ],
        [
            ("A", "ask", "S", "req"),
            ("S", "answer", "A", "reply"),
            ("B", "out", "A", "in"),
        ],
        end_time=100,
    )
    s = Scheduler(spec, {"A": [TimerSet("go", 0)], "B": [TimerSet("b", 7)]})
    s.build_call("A")
    s.accept(
        "A",
        Result(
            t_end=0,
            outputs=(Output("ask", "q", request_id="q1"),),
            wake_on=WakeOnReplies(frozenset({"q1"})),
        ),
    )
    return s


def test_held_inputs_never_take_effect_before_their_own_position() -> None:
    """Naive rule: release every held input into the reply's
    batch, so an input stamped 7 would take effect at the reply's time 5."""
    s = _waiting()
    s.build_call("B")
    s.accept("B", _emit(7, "m7"))
    request = s.build_call("S")
    s.accept(
        "S",
        Result(
            t_end=5, outputs=(Output("answer", "r", reply_to=request.inputs[0].id),)
        ),
    )
    reply_batch = s.build_call("A")
    assert reply_batch.batch_position == P(5, 1)
    assert [(i.value, i.reply_to) for i in reply_batch.inputs] == [("r", "q1")]
    s.accept("A", Result(t_end=5))
    later = s.build_call("A")
    assert later.batch_position == P(7, 1)
    assert [(i.value, i.stamp, i.effective) for i in later.inputs] == [("m7", 7, 7)]


def test_eager_advance_never_calls_a_waiting_component() -> None:
    s = _waiting()
    assert "A" not in {c.name for c in s.eager_candidates()}


def test_reasserted_or_widened_wake_on_keeps_inputs_held() -> None:
    """Naive rule: release held inputs on any call, so a timer
    that fires while j waits for a reply would hand over inputs it must not see."""
    spec = _spec(
        [ComponentDecl("A", ports={"ask": PortKind.REQUEST}), ComponentDecl("B")],
        [("B", "out", "A", "in")],
        end_time=100,
    )
    s = Scheduler(spec, {"A": [TimerSet("go", 0)], "B": [TimerSet("b", 1)]})
    s.build_call("A")
    s.accept(
        "A",
        Result(
            t_end=0,
            outputs=(Output("ask", "q", request_id="q1"),),
            timers=(TimerSet("give-up", 3), TimerSet("keep", 2)),
            wake_on=WakeOnReplies(frozenset({"q1"})),
        ),
    )
    s.build_call("B")
    s.accept("B", _emit(1, "m1"))
    # While inputs are held, the bound is (t_b, m_b + 1).
    assert s.bound_limit("A") == P(2, 1)
    s.build_call("A")
    s.accept("A", Result(t_end=2, wake_on=WakeOnReplies(frozenset({"q1"}))))
    assert s.next_event("A") == P(3)  # m1 is still held
    s.build_call("A")
    s.accept("A", Result(t_end=3, wake_on=WakeOnTimers()))  # widened: still held
    assert s.next_event("A") is None
    s.step_framework()
    end = s.end
    assert end is not None and end.condition == "quiescence"
    assert end.held == {"A": ("in:1.1:B:0:A:in",)}
    assert end.unanswered == {"A": ("q1",)}


def test_drop_releases_held_inputs_at_t_b_m_b_plus_one() -> None:
    case = next(
        c
        for c in load_vector_cases("scheduling-1-v4.json")
        if c.name == "dropping-wake-on-releases-at-next-microstep"
    )
    expected = case.expected
    assert isinstance(expected, dict)
    assert ["A", [3, 1], [], [["B", [2, 1], [3, 1], "m2", None]]] in expected["batches"]


# sampled receivers ------------------------------------------------------------


def test_a_sampled_receiver_is_bounded_by_its_safe_time() -> None:
    """Naive rule: bound a sampled receiver by its next sample point, so it
    could pass an input that lands on a sample point at a later microstep."""
    spec = _spec(
        [ComponentDecl("S"), ComponentDecl("R", sampled=5)],
        [("S", "out", "R", "in")],
        end_time=100,
    )
    s = Scheduler(spec, {"S": [TimerSet("s", 5)], "R": [TimerSet("r", 5)]})
    assert s.safe_time("R").value == P(5, 1)
    assert s.bound_limit("R") == P(5, 1)
    request = s.build_call("R")
    assert request.bound == 5
    s.accept("R", Result(t_end=5))
    s.build_call("S")
    s.accept("S", _emit(5, "on the grid"))
    assert s.next_event("R") == P(5, 1)


# populations -------------------------------------------------------------


def _population(
    max_instances: int = 2, managers: tuple[str, ...] = ("W",)
) -> ScheduleSpec:
    template = DynamicGroup(
        id="agents",
        instance=ComponentDecl(INSTANCE),
        connections=(
            Connection("W", "obs", INSTANCE, "obs"),
            Connection(INSTANCE, "act", "W", "act"),
            Connection(INSTANCE, "act", "X", "in"),
        ),
        max_instances=max_instances,
        managers=managers,
    )
    ports = {
        "pop": PortKind.DYNAMIC_INSTANCE_REQUEST,
        "pop-reply": PortKind.DYNAMIC_INSTANCE_REPLY,
    }
    return _spec(
        [
            ComponentDecl("W", ports=ports),
            ComponentDecl("X"),
            ComponentDecl("V", ports=ports),
        ],
        [("W", "obs", "X", "obs")],
        dynamic_instances=(template,),
        end_time=100,
    )


def _add(role: str = "a") -> Output:
    return Output("pop", {"kind": "add", "group": "agents", "name": role})


def _request(role: str = "a") -> dict[str, object]:
    return {"kind": "add", "group": "agents", "name": role}


def test_virtual_member_bounds_receivers_of_future_members() -> None:
    """Naive rule: no path from the requester, so X could advance past the
    moment at which a newborn member first sends to it."""
    s = Scheduler(_population(), {"W": [TimerSet("t", 3)], "X": [TimerSet("x", 4)]})
    # W can emit an add at (3, 1); the member activates at (3, 2) and can emit at
    # (3, 3) through its initial timers.
    assert s.safe_time("X").value == P(3, 1)  # also through W's direct obs edge
    spec = _population()
    spec = ScheduleSpec(
        instances=spec.instances,
        connections=(),
        dynamic_instances=spec.dynamic_instances,
        end_time=100,
    )
    s = Scheduler(spec, {"W": [TimerSet("t", 3)], "X": [TimerSet("x", 4)]})
    assert s.safe_time("X").value == P(3, 3)
    assert s.callable() == ("W",)


def test_add_reply_member_timers_and_removal_edge() -> None:
    s = Scheduler(_population(), {"W": [TimerSet("t", 3)]})
    s.build_call("W")
    commit = s.accept(
        "W", Result(t_end=3, outputs=(_add(),), timers=(TimerSet("t2", 6),))
    )
    assert commit.added == (InstanceAdded("agents-1", "agents", "a", None, 3),)
    assert s.status("agents-1") is Status.INITIALIZING
    # the reply comes from `awere` at (p.t, p.m + 1) on W's reply port.
    s.initialize_instance("agents-1", [TimerSet("born", 3), TimerSet("later", 8)])
    request = s.build_call("W")
    assert request.batch_position == P(3, 2)
    assert [(i.sender, i.port, i.value) for i in request.inputs] == [
        (
            "awere",
            "pop-reply",
            {"kind": "added", "instance": "agents-1", "name": "a"},
        )
    ]
    s.accept("W", Result(t_end=3))
    # The member's initial timer at the add time takes (3, 2).
    assert s.next_event("agents-1") == P(3, 2)
    s.build_call("agents-1")
    s.accept("agents-1", Result(t_end=3))
    # R_m: W's timer at 6 can emit a remove at (6, 1), effective (6, 2).
    assert s.safe_time("agents-1").removal == P(6, 2)
    assert "agents-1" not in s.callable()  # its timer at 8 is past R_m
    s.build_call("W")
    s.accept(
        "W",
        Result(
            t_end=6,
            outputs=(Output("pop", {"kind": "remove", "instance": "agents-1"}),),
        ),
    )
    s.step_framework()
    assert s.status("agents-1") is Status.REMOVED


def test_refusals_are_typed_model_events() -> None:
    s = Scheduler(_population(max_instances=1), {"W": [TimerSet("t", 0)]})
    s.build_call("W")
    s.accept(
        "W",
        Result(
            t_end=0,
            outputs=(
                _add("first"),
                _add("second"),
                Output("pop", {"kind": "add", "group": "nope"}),
                Output("pop", {"kind": "remove", "instance": "agents-9"}),
            ),
        ),
    )
    s.initialize_instance("agents-1", [])
    replies = [i.value for i in s.build_call("W").inputs]
    assert replies == [
        {"kind": "added", "instance": "agents-1", "name": "first"},
        {"kind": "refused", "request": "add", "reason": "max_instances"},
        {"kind": "refused", "request": "add", "reason": "unknown_group"},
        {"kind": "refused", "request": "remove", "reason": "unknown_instance"},
    ]


def test_a_population_reply_carries_no_reply_to_even_for_a_request_with_an_id() -> None:
    """Under S3 3.8, a requester matches population replies to requests in order.
    The framework omits `reply_to` even when the request supplied a `request_id`."""
    s = Scheduler(_population(max_instances=1), {"W": [TimerSet("t", 0)]})
    s.build_call("W")
    s.accept(
        "W",
        Result(
            t_end=0,
            outputs=(
                Output("pop", _add("a").value, request_id="q1"),
                Output("pop", _add("b").value, request_id="q2"),
                Output("pop", {"kind": "remove", "instance": "nope"}, request_id="q3"),
                _add("c"),
            ),
        ),
    )
    s.initialize_instance("agents-1", [])
    inputs = s.build_call("W").inputs
    replies = [(cast(dict[str, str], i.value)["kind"], i.reply_to) for i in inputs]
    assert replies == [
        ("added", None),
        ("refused", None),
        ("refused", None),
        ("refused", None),
    ]


def test_dynamic_instance_replies_report_distinct_outcomes() -> None:
    s = Scheduler(_population(max_instances=1), {"W": [TimerSet("t", 0)]})
    s.build_call("W")
    s.accept(
        "W",
        Result(
            t_end=0,
            outputs=(
                Output("pop", {"kind": "add", "group": "agents", "name": "a"}),
                Output("pop", {"kind": "add", "group": "agents", "name": "b"}),
                Output("pop", {"kind": "add", "group": "nowhere", "name": "c"}),
                Output("pop", {"kind": "remove", "instance": "agents-9"}),
            ),
        ),
    )
    s.initialize_instance("agents-1", [])
    replies = [i.value for i in s.build_call("W").inputs]
    assert replies == [
        {"kind": "added", "instance": "agents-1", "name": "a"},
        {"kind": "refused", "request": "add", "reason": "max_instances"},
        {"kind": "refused", "request": "add", "reason": "unknown_group"},
        {"kind": "refused", "request": "remove", "reason": "unknown_instance"},
    ]


def test_a_population_reply_repeats_the_reference_of_its_request() -> None:
    """`add` and `remove` carry an optional text `reference`, and every reply to a
    request that carried one repeats it (added, removed, refused). A request without
    one gets a reply without one."""
    s = Scheduler(_population(max_instances=1), {"W": [TimerSet("t", 0)]})
    s.build_call("W")
    s.accept(
        "W",
        Result(
            t_end=0,
            outputs=(
                Output("pop", {**_request("a"), "reference": "r1"}),
                Output("pop", {**_request("b"), "reference": "r2"}),
                Output("pop", _request("c")),  # no reference
                Output(
                    "pop",
                    {"kind": "remove", "instance": "agents-9", "reference": "r4"},
                ),
                Output("pop", {"kind": "remove", "instance": "agents-9"}),
            ),
        ),
    )
    s.initialize_instance("agents-1", [])
    replies = [i.value for i in s.build_call("W").inputs]
    assert replies == [
        {"kind": "added", "instance": "agents-1", "name": "a", "reference": "r1"},
        {
            "kind": "refused",
            "request": "add",
            "reason": "max_instances",
            "reference": "r2",
        },
        {"kind": "refused", "request": "add", "reason": "max_instances"},
        {
            "kind": "refused",
            "request": "remove",
            "reason": "unknown_instance",
            "reference": "r4",
        },
        {"kind": "refused", "request": "remove", "reason": "unknown_instance"},
    ]


def test_a_removal_reply_repeats_the_reference() -> None:
    s = Scheduler(_population(), {"W": [TimerSet("t", 0)]})
    s.build_call("W")
    s.accept("W", Result(t_end=0, outputs=(_add("a"),)))
    s.initialize_instance("agents-1", [])
    s.build_call("W")
    s.accept(
        "W",
        Result(
            t_end=1,
            outputs=(
                Output(
                    "pop",
                    {"kind": "remove", "instance": "agents-1", "reference": "bye"},
                ),
            ),
        ),
    )
    replies = [i.value for i in s.build_call("W").inputs]
    assert replies == [{"kind": "removed", "instance": "agents-1", "reference": "bye"}]


@pytest.mark.parametrize("reference", [1, None, ["r"], {"id": "r"}])
def test_a_reference_that_is_not_text_is_a_malformed_request(reference: object) -> None:
    s = Scheduler(_population(), {"W": [TimerSet("t", 0)]})
    s.build_call("W")
    value = {**_request("a"), "reference": reference}
    with pytest.raises(ReturnViolation) as error:
        s.accept("W", Result(t_end=0, outputs=(Output("pop", value),)))
    assert error.value.kind is ViolationKind.DYNAMIC_INSTANCE_REQUEST_INVALID


def test_malformed_population_request_is_a_protocol_violation() -> None:
    s = Scheduler(_population(), {"W": [TimerSet("t", 0)]})
    s.build_call("W")
    with pytest.raises(ReturnViolation) as error:
        s.accept("W", Result(t_end=0, outputs=(Output("pop", "add please"),)))
    assert error.value.kind is ViolationKind.DYNAMIC_INSTANCE_REQUEST_INVALID


def test_a_template_has_exactly_one_requester() -> None:
    """Two requesters of one template would make capacity and
    removals depend on commit order."""
    with pytest.raises(SchedulerError, match="exactly one"):
        Scheduler(_population(managers=("W", "V")))
    with pytest.raises(SchedulerError, match="exactly one"):
        Scheduler(_population(managers=()))


def test_members_are_numbered_per_template() -> None:
    """`member-<template>-N`: ids never depend on the order in which different
    templates' requesters commit."""
    ports = {
        "pop": PortKind.DYNAMIC_INSTANCE_REQUEST,
        "pop-reply": PortKind.DYNAMIC_INSTANCE_REPLY,
    }
    templates = tuple(
        DynamicGroup(
            id=name,
            instance=ComponentDecl(INSTANCE),
            connections=(Connection(INSTANCE, "act", "X", "in"),),
            max_instances=5,
            managers=(requester,),
        )
        for name, requester in (("agents", "W"), ("crowd", "V"))
    )
    spec = _spec(
        [
            ComponentDecl("W", ports=ports),
            ComponentDecl("V", ports=ports),
            ComponentDecl("X"),
        ],
        dynamic_instances=templates,
        end_time=100,
    )
    s = Scheduler(spec, {"W": [TimerSet("t", 0)], "V": [TimerSet("t", 0)]})
    for name in ("V", "W"):
        s.build_call(name)
    v = s.accept(
        "V",
        Result(
            t_end=0,
            outputs=(
                Output("pop", {"kind": "add", "group": "crowd"}),
                Output("pop", {"kind": "add", "group": "crowd"}),
            ),
        ),
    )
    w = s.accept("W", Result(t_end=0, outputs=(_add("w1"),)))
    assert [a.instance for a in v.added] == ["crowd-1", "crowd-2"]
    assert [a.instance for a in w.added] == ["agents-1"]
    # A requester of another template is not authorized.
    s.initialize_instance("crowd-1", [])
    s.initialize_instance("crowd-2", [])
    s.initialize_instance("agents-1", [])
    s.build_call("W")
    s.accept(
        "W",
        Result(
            t_end=0,
            outputs=(Output("pop", {"kind": "remove", "instance": "crowd-1"}),),
        ),
    )
    request = s.build_call("W")
    assert request.inputs[-1].value == {
        "kind": "refused",
        "request": "remove",
        "reason": "not_authorized",
    }


def test_an_output_before_activation_is_dropped_and_journaled() -> None:
    """m-7: the requester's own output in the add's call precedes the member."""
    s = Scheduler(_population(), {"W": [TimerSet("t", 3)]})
    s.build_call("W")
    s.accept("W", Result(t_end=3, outputs=(_add(), Output("obs", "before"))))
    drops = [(d.receiver, d.reason) for d in s.journal.drops]
    assert drops == [("agents-1", "before_activation")]
    # It is not part of the trajectory: whether it exists depends on commit order.
    assert s.trajectory().drops == ()


def test_outputs_committed_before_an_add_still_reach_the_member() -> None:
    """A sender can run ahead of the requester: its outputs at or after the member's
    activation reach the member whatever the order of commits."""
    template = DynamicGroup(
        id="agents",
        instance=ComponentDecl(INSTANCE),
        connections=(Connection("C", "out", INSTANCE, "in"),),
        max_instances=1,
        managers=("W",),
    )
    ports = {
        "pop": PortKind.DYNAMIC_INSTANCE_REQUEST,
        "pop-reply": PortKind.DYNAMIC_INSTANCE_REPLY,
    }
    spec = _spec(
        [ComponentDecl("W", ports=ports), ComponentDecl("C")],
        dynamic_instances=(template,),
    )
    s = Scheduler(
        spec, {"W": [TimerSet("t", 5)], "C": [TimerSet("c", 4), TimerSet("d", 9)]}
    )
    for _ in range(2):
        s.build_call("C")
        t = s.journal.batches[-1].position.t_ticks
        s.accept("C", _emit(t, f"c{t}"))
    s.build_call("W")
    s.accept("W", Result(t_end=5, outputs=(_add(),)))
    s.initialize_instance("agents-1", [])
    s.build_call("W")  # the population reply
    s.accept("W", Result(t_end=5))
    request = s.build_call("agents-1")
    # c4 at (4, 1) is before the activation (5, 2); c9 at (9, 1) reaches it.
    assert [i.value for i in request.inputs] == ["c9"]


# bound time, timers at t_end, R3 for `end` ------------------------


def _single(
    end_time: int = 20, lookahead: int = 0, run_ending: bool = False
) -> Scheduler:
    spec = _spec(
        [
            ComponentDecl("A", lookahead=lookahead, run_ending=run_ending),
            ComponentDecl("B"),
        ],
        [("A", "out", "B", "in")],
        end_time=end_time,
    )
    s = Scheduler(spec, {"A": [TimerSet("s", 2)]})
    s.build_call("A")
    return s


def test_activity_at_the_bound_time_is_a_timer() -> None:
    """Naive rule: an inclusive bound time, so an output at B.t
    could meet an input that arrives at (B.t, 0)."""
    s = _single()
    with pytest.raises(ReturnViolation) as error:
        s.accept("A", _emit(20, "at bound"))
    assert error.value.kind is ViolationKind.OUTPUT_AT_BOUND_TIME
    commit = s.accept("A", Result(t_end=20))
    assert commit.tau == P(20)


def test_bounds_below_t_b_m_b_plus_one_or_above_b_are_refused() -> None:
    spec = _spec([ComponentDecl("A")], end_time=20)
    s = Scheduler(spec, {"A": [TimerSet("s", 2)]})
    with pytest.raises(SchedulerError):
        s.build_call("A", bound=P(2))
    with pytest.raises(SchedulerError):
        s.build_call("A", bound=P(20, 1))
    request = s.build_call("A", bound=P(2, 1))
    assert request.bound == 2


@pytest.mark.parametrize(
    ("result", "timer_position", "tau"),
    [
        (Result(t_end=2, timers=(TimerSet("c", 2),)), P(2, 1), P(2, 1)),
        (Result(t_end=5, timers=(TimerSet("c", 5),)), P(5), P(5)),
        (_emit(5, "o", timers=(TimerSet("c", 5),)), P(5, 1), P(5, 1)),
        (_emit(2, "o", timers=(TimerSet("c", 9),)), P(9), P(2, 1)),
    ],
)
def test_timers_at_t_end_and_tau(
    result: Result, timer_position: Position, tau: Position
) -> None:
    """Naive rule: every timer at t_end takes the outputs' position,
    which after a silent call would put it before τ."""
    s = _single()
    commit = s.accept("A", result)
    assert commit.tau == tau
    assert s.next_event("A") == timer_position


def test_end_follows_the_output_rule_and_ignores_lookahead() -> None:
    """`end` takes the output position, needs t_end < B.t when t_end is
    after t_b, and is not delayed by L."""
    s = _single(lookahead=5, run_ending=True)
    with pytest.raises(ReturnViolation) as error:
        s.accept("A", Result(t_end=20, end=End("stop")))
    assert error.value.kind is ViolationKind.OUTPUT_AT_BOUND_TIME
    commit = s.accept("A", Result(t_end=2, end=End("stop")))
    assert commit.position == P(2, 1) and commit.ended
    assert s.pending_end() == P(2, 1)


# max_messages by position ---------------------------------------------------------


def test_max_messages_counts_only_below_the_frontier() -> None:
    """Naive rule: count outputs as they are committed, so a fast
    component that runs ahead decides where the run ends."""
    spec = _spec(
        [ComponentDecl("Fast"), ComponentDecl("Slow")],
        max_messages=3,
    )
    initial = {
        "Fast": [TimerSet(f"f{t}", t) for t in (10, 20, 30, 40)],
        "Slow": [TimerSet(f"s{t}", t) for t in (1, 2, 3, 4)],
    }
    s = Scheduler(spec, initial)
    for _ in range(4):
        s.build_call("Fast")
        t = s.journal.batches[-1].position.t_ticks
        s.accept("Fast", _emit(t, f"fast{t}"))
    assert s.pending_end() is None
    for _ in range(3):
        s.build_call("Slow")
        t = s.journal.batches[-1].position.t_ticks
        s.accept("Slow", _emit(t, f"slow{t}"))
    s.step_framework()
    end = s.end
    assert end is not None
    assert (end.condition, end.position) == ("max_messages", P(3, 1))
    assert end.after_end == tuple(("Fast", P(t, 1), 0) for t in (10, 20, 30, 40))


# changes applied to a mixed-time state -----------------------------------------------


def test_change_check_through_x_and_the_earliest_time() -> None:
    """Naive rule: check only the target's τ, so an injection
    that makes a monitor end earlier would land before senders that ran ahead."""
    case = next(
        c
        for c in load_vector_cases("scheduling-1-v11.json")
        if c.name == "mixed-time-state"
    )
    executor = executor_from_case(case.input)
    run_schedule(executor, [["drive_except", []]])
    cut = executor.scheduler.cut_state()
    monitor = check_injection(cut, "M", 1)
    assert not monitor.admissible
    assert [(c.component, c.term) for c in monitor.conflicts] == [("R", "run_end")]
    assert monitor.earliest_time == 20
    retry = check_injection(cut, "M", monitor.earliest_time)
    assert retry.admissible
    # Placement is after every microstep used at that time.
    assert place(cut, 20).microstep > executor.scheduler.tau("R").microstep


def test_change_at_a_single_time_cut_always_passes() -> None:
    spec = _spec(
        [
            ComponentDecl("P"),
            ComponentDecl("Q", lookahead=3),
            ComponentDecl("M", run_ending=True),
        ],
        [("P", "out", "Q", "in"), ("Q", "out", "M", "in"), ("M", "out", "P", "in")],
        checkpoints=(10,),
        end_time=30,
    )
    s = Scheduler(spec, {"P": [TimerSet("p", 2), TimerSet("p2", 12)]})
    while not s.journal.cuts:
        while s.step_framework() is not None:
            pass
        if s.journal.cuts:
            break
        name = s.callable()[0]
        s.build_call(name)
        t = s.journal.batches[-1].position.t_ticks
        s.accept(name, _emit(t, "x") if name == "P" else Result(t_end=t))
    cut = s.cut_state()
    for target in ("P", "Q", "M"):
        assert check_injection(cut, target, 10).admissible


# deterministic input ids ------------------------------------------------------------


def test_input_ids_do_not_depend_on_commit_order() -> None:
    """Naive rule: number inputs in commit order, which differs between
    runs; ids come from (position, sender, emission index, receiver, port)."""
    case = next(
        c
        for c in load_vector_cases("scheduling-1-v5.json")
        if c.name == "monitor-tap-any-order"
    )
    texts = set()
    for seed in (None, 1, 2, 3, 4):
        executor = executor_from_case(case.input)
        drive_run(executor, seed=seed)
        texts.add(json.dumps(executor.scheduler.trajectory().to_json(), sort_keys=True))
    assert len(texts) == 1
    trajectory = json.loads(texts.pop())
    ids = [i["id"] for b in trajectory["batches"] for i in b["inputs"]]
    assert "in:10.2:A1:0:W:act" in ids and len(ids) == len(set(ids))


# Engine units ---------------------------------------------------------------------------


def test_timer_table_replace_cancel_and_fire() -> None:
    spec = _spec([ComponentDecl("A")], end_time=50)
    s = Scheduler(spec, {"A": [TimerSet("t", 3)]})
    s.build_call("A")
    s.accept(
        "A",
        Result(
            t_end=3,
            cancel=("unknown",),
            timers=(TimerSet("u", 9), TimerSet("v", 7)),
        ),
    )
    assert s.journal.timer_cancels_unknown == [("A", "unknown")]
    s.build_call("A")
    s.accept("A", Result(t_end=7, timers=(TimerSet("u", 8),), cancel=("v",)))
    assert s.next_event("A") == P(8)
    request = s.build_call("A")
    assert [t.id for t in request.timers] == ["u"]
    s.accept("A", Result(t_end=8))
    assert s.next_event("A") is None


@pytest.mark.parametrize(
    ("connections", "message"),
    [
        ([("A", "ask", "S", "q")], "no reply connection back"),
        (
            [
                ("A", "ask", "S", "q"),
                ("S", "answer", "A", "r"),
                ("S", "answer", "A", "r2"),
            ],
            "distinct reply ports",
        ),
        (
            [
                ("A", "ask", "S", "q"),
                ("S", "answer", "A", "r"),
                ("S", "answer", "B", "r"),
            ],
            "sends it no requests",
        ),
    ],
)
def test_replies_need_a_reverse_connection_to_each_requester(
    connections: list[tuple[str, str, str, str]], message: str
) -> None:
    """m-8: refused at construction, like request fan-out."""
    spec = _spec(
        [
            ComponentDecl("A", ports={"ask": PortKind.REQUEST}),
            ComponentDecl("S", ports={"answer": PortKind.REPLY}),
            ComponentDecl("B"),
        ],
        connections,
    )
    with pytest.raises(SchedulerError, match=message):
        Scheduler(spec)


def test_request_fan_out_is_refused() -> None:
    spec = _spec(
        [
            ComponentDecl("A", ports={"ask": PortKind.REQUEST}),
            ComponentDecl("B"),
            ComponentDecl("C"),
        ],
        [("A", "ask", "B", "q"), ("A", "ask", "C", "q")],
    )
    with pytest.raises(SchedulerError, match="fan-out"):
        Scheduler(spec)


def test_replies_route_to_the_requester_only_and_need_an_outstanding_request() -> None:
    spec = _spec(
        [
            ComponentDecl("A", ports={"ask": PortKind.REQUEST}),
            ComponentDecl("S", ports={"answer": PortKind.REPLY}),
            ComponentDecl("Other", ports={"ask": PortKind.REQUEST}),
        ],
        [
            ("A", "ask", "S", "req"),
            ("Other", "ask", "S", "req"),
            ("S", "answer", "A", "reply"),
            ("S", "answer", "Other", "reply"),
        ],
    )
    s = Scheduler(spec, {"A": [TimerSet("go", 0)]})
    s.build_call("A")
    with pytest.raises(ReturnViolation) as error:
        s.accept("A", Result(t_end=0, outputs=(Output("ask", "q"),)))
    assert error.value.kind is ViolationKind.REQUEST_WITHOUT_ID
    s.accept("A", Result(t_end=0, outputs=(Output("ask", "q", request_id="q1"),)))
    request = s.build_call("S")
    with pytest.raises(ReturnViolation) as error:
        s.accept(
            "S", Result(t_end=0, outputs=(Output("answer", "r", reply_to="nope"),))
        )
    assert error.value.kind is ViolationKind.REPLY_UNKNOWN_REQUEST
    commit = s.accept(
        "S",
        Result(
            t_end=0, outputs=(Output("answer", "r", reply_to=request.inputs[0].id),)
        ),
    )
    assert commit.outputs[0].deliveries == ("in:0.2:S:0:A:reply",)
    reply = s.build_call("A").inputs[0]
    assert reply.reply_to == "q1" and reply.sender == "S"


def _asker_and_server() -> Scheduler:
    spec = _spec(
        [
            ComponentDecl("A", ports={"ask": PortKind.REQUEST}),
            ComponentDecl("S", ports={"answer": PortKind.REPLY}),
        ],
        [("A", "ask", "S", "req"), ("S", "answer", "A", "reply")],
    )
    return Scheduler(spec, {"A": [TimerSet("go", 0)]})


_ASK = Output("ask", "q", request_id="q1")


def _answer(s: Scheduler, value: str) -> None:
    request = s.build_call("S")
    reply = Output("answer", value, reply_to=request.inputs[0].id)
    s.accept("S", Result(t_end=request.t, outputs=(reply,)))


def test_request_id_is_refused_while_the_request_is_open() -> None:
    """Under S3 3.4 item 1, each ID must be unique among the sender's open requests.
    This covers requests in one result, unanswered requests, and committed replies
    that have yet to reach the sender."""
    s = _asker_and_server()
    call = s.build_call("A")
    with pytest.raises(ReturnViolation) as error:
        s.accept("A", Result(t_end=call.t, outputs=(_ASK, _ASK)))
    assert error.value.kind is ViolationKind.REQUEST_ID_REUSED
    s.accept(
        "A", Result(t_end=call.t, outputs=(_ASK,), timers=(TimerSet("again", call.t),))
    )
    asker = s._component("A")
    # Unanswered: the id is open, so a second request with it is refused and has
    # no effect.
    second = s.build_call("A")
    with pytest.raises(ReturnViolation) as error:
        s.accept("A", Result(t_end=second.t, outputs=(_ASK,)))
    assert error.value.kind is ViolationKind.REQUEST_ID_REUSED
    s.accept("A", Result(t_end=second.t))
    _answer(s, "r")
    # Answered, but the reply waits in A's pending inputs: the id is still open.
    assert not asker.outstanding
    assert [i.reply_to for i in asker.pending] == ["q1"]
    assert s._request_open(asker, "q1")


def test_request_id_may_be_reused_after_the_answer() -> None:
    """Once the reply is handed over the id is free. The state holds open requests
    only (it does not grow with the requests of a run), and each reply reaches
    the request it answers."""
    s = _asker_and_server()
    for round_ in range(5):
        call = s.build_call("A")
        assert [i.reply_to for i in call.inputs] == (["q1"] if round_ else [])
        assert not s._request_open(s._component("A"), "q1")
        s.accept("A", Result(t_end=call.t, outputs=(_ASK,)))
        assert s._request_open(s._component("A"), "q1")
        _answer(s, f"r{round_}")
    component = s._component("A")
    assert not hasattr(component, "used_request_ids")
    assert "used_request_ids" not in encode_component(component)
    assert s._component("S").delivered_requests == {}
    assert [item.value for item in component.pending] == ["r4"]


def test_planned_injection_from_awere_and_checkpoint_busy_until() -> None:
    spec = _spec(
        [ComponentDecl("A"), ComponentDecl("C", duration=DurationSource.MEASURED)],
        [("A", "out", "C", "in")],
        injections=(Injection(P(4), "C", "in", "poke"),),
        checkpoints=(6,),
        end_time=40,
    )
    executor = start(
        spec,
        {
            "A": Raw([]),
            "C": table_component({"rules": [{"on": {"any": True}, "do": {}}]}),
        },
        durations={"C": [5]},
    )
    s = executor.scheduler
    assert s.step_framework() is not None  # the injection at (4, 0)
    request = s.build_call("C")
    assert [(i.sender, i.value) for i in request.inputs] == [("awere", "poke")]
    s.accept("C", Result(t_end=None), measured_duration=5)
    assert s.tau("C") == P(9)
    assert s.step_framework() is not None  # the checkpoint at 6
    cut = s.journal.cuts[0]
    assert cut.time == 6 and cut.components["C"].busy_until == 9


def test_eager_call_mechanics_with_a_threshold_policy() -> None:
    """Only `never` ships; the mechanics are checked with a test policy (4.13)."""

    class Threshold:
        def select(
            self, candidates: Sequence[EagerCandidate]
        ) -> list[tuple[str, Position]]:
            return [(c.name, c.limit) for c in candidates if c.limit is not None]

    spec = _spec(
        [ComponentDecl("A"), ComponentDecl("B")],
        [("A", "out", "B", "in")],
        end_time=30,
    )
    s = Scheduler(spec, {"A": [TimerSet("a", 10)], "B": [TimerSet("b", 20)]})
    # B's next event (20, 0) is not before S_B = (10, 1): B is not callable, and
    # an eager call may advance it up to min(S_B, N_B).
    candidates = s.eager_candidates()
    assert [(c.name, c.limit) for c in candidates] == [("B", P(10, 1))]
    assert Never().select(candidates) == []
    calls = [
        s.build_eager_call(name, bound)
        for name, bound in Threshold().select(candidates)
    ]
    assert [c.component for c in calls] == ["B"]
    eager = calls[0]
    assert eager.eager and eager.inputs == () and eager.timers == ()
    assert eager.execution == "exec:B:eager:0.0:0" and eager.bound == 10
    with pytest.raises(ReturnViolation) as error:
        s.accept("B", _emit(10, "no"))
    assert error.value.kind is ViolationKind.EAGER_OUTPUT
    with pytest.raises(ReturnViolation) as error:
        s.accept("B", Result(t_end=10, end=End("no")))
    assert error.value.kind is ViolationKind.EAGER_END
    with pytest.raises(ReturnViolation) as error:
        s.accept("B", Result(t_end=10, timers=(TimerSet("x", 14),)))
    assert error.value.kind is ViolationKind.EAGER_TIMER_BEFORE_NEXT_EVENT
    commit = s.accept("B", Result(t_end=10, timers=(TimerSet("y", 22),)))
    assert commit.tau == P(10)
    assert s.view().nodes["B"].start == P(20, 1)


def test_order_inputs_by_origin_then_shuffled_senders_then_emission() -> None:
    items = [
        ("B", P(6, 1), 1),
        ("A", P(7, 1), 0),
        ("B", P(6, 1), 0),
        ("A", P(6, 1), 0),
    ]
    ordered = order_inputs(
        items,
        setting=SeededShuffle(3),
        receiver="R",
        origin=lambda i: i[1],
        sender=lambda i: i[0],
        emission=lambda i: (i[2],),
    )
    assert ordered[-1] == ("A", P(7, 1), 0)
    b_items = [i for i in ordered if i[0] == "B"]
    assert b_items == [("B", P(6, 1), 0), ("B", P(6, 1), 1)]


def test_user_stop_waits_for_calls_in_flight() -> None:
    s = Scheduler(_spec([ComponentDecl("A")]), {"A": [TimerSet("a", 1)]})
    s.build_call("A")
    with pytest.raises(SchedulerError):
        s.stop()
    s.accept("A", Result(t_end=1))
    assert s.stop().condition == "user_stop"
    assert s.callable() == ()


def test_all_ended() -> None:
    s = Scheduler(_spec([ComponentDecl("A")]), {"A": [TimerSet("a", 1)]})
    s.build_call("A")
    s.accept("A", Result(t_end=1, end=End("done")))
    s.step_framework()
    end = s.end
    assert end is not None and (end.condition, end.position) == ("all_ended", P(1, 1))


def _ends_of(a_first: bool) -> tuple[str, Position | None, str | None]:
    """Two unconnected components end themselves at 20 (A) and 10 (R, run-ending).

    A is callable while R's call is in flight. With `a_first`, A is called and
    commits before R does; otherwise R commits before A is called, and A is no
    longer callable (its safe time is the pending end).
    """
    s = Scheduler(
        _spec([ComponentDecl("A"), ComponentDecl("R", run_ending=True)]),
        {"A": [TimerSet("a", 20)], "R": [TimerSet("r", 10)]},
    )
    s.build_call("R")
    if a_first:
        s.build_call("A")
        s.accept("A", Result(t_end=20, end=End("done")))
        while s.end is None and s.step_framework() is not None:
            pass
    s.accept("R", Result(t_end=10, end=End("done")))
    while s.end is None and s.step_framework() is not None:
        pass
    end = s.end
    assert end is not None
    return end.condition, end.position, end.ends[0].component


def test_a_pending_end_wins_over_all_ended_in_any_commit_order() -> None:
    """S4 4.12.3, 4.14. Naive rule: when no component is live the run ends as
    `all_ended` at the latest end, so a pending end that was settled earlier is
    overridden or not depending on the order in which the calls committed."""
    first = _ends_of(True)
    second = _ends_of(False)
    assert first == second
    assert first[0] != "all_ended" and first[1] == P(10, 1)


def test_all_ended_reports_the_latest_end_across_a_restore() -> None:
    """The latest end of a component is part of the state, so `all_ended` is at the
    same position whether or not the scheduler was restored in between."""
    spec = _spec([ComponentDecl("A"), ComponentDecl("B")])
    initial = {"A": [TimerSet("a", 50)], "B": [TimerSet("b", 40)]}

    def finish(restored: bool) -> Position | None:
        s = Scheduler(spec, initial)
        s.build_call("A")
        s.accept("A", Result(t_end=50, end=End("done")))
        if restored:
            s = Scheduler.from_state(spec, s.state())
        s.build_call("B")
        s.accept("B", Result(t_end=40, end=End("done")))
        s.step_framework()
        assert s.end is not None and s.end.condition == "all_ended"
        return s.end.position

    assert finish(True) == finish(False) == P(50, 1)


@pytest.mark.parametrize("damage", ["drop_component", "bad_position", "bad_format"])
def test_a_malformed_scheduler_state_is_a_scheduler_error(damage: str) -> None:
    """Not a KeyError or an AssertionError (which `python -O` would not even raise)."""
    spec = _spec([ComponentDecl("A")])
    state = json.loads(json.dumps(Scheduler(spec, {"A": [TimerSet("a", 5)]}).state()))
    if damage == "drop_component":
        del state["components"]["A"]
    elif damage == "bad_position":
        state["components"]["A"]["tau"] = "soon"
    else:
        state["checkpoints"] = 7
    with pytest.raises(SchedulerError, match="malformed|position"):
        Scheduler.from_state(spec, state)


def test_reply_port_must_route_to_the_delivered_requester() -> None:
    s = Scheduler(
        _spec(
            [
                ComponentDecl("A", ports={"ask": PortKind.REQUEST}),
                ComponentDecl(
                    "S", ports={"answer": PortKind.REPLY, "other": PortKind.REPLY}
                ),
                ComponentDecl("B", ports={"ask": PortKind.REQUEST}),
            ],
            [
                ("A", "ask", "S", "req"),
                ("B", "ask", "S", "req"),
                ("S", "answer", "A", "reply"),
                ("S", "other", "B", "reply"),
            ],
        ),
        {"A": [TimerSet("go", 0)]},
    )
    s.build_call("A")
    s.accept("A", Result(0, (Output("ask", 1, request_id="x"),)))
    call = s.build_call("S")
    with pytest.raises(ReturnViolation, match="reply_unknown_request"):
        s.accept("S", Result(0, (Output("other", 1, reply_to=call.inputs[0].id),)))


@pytest.mark.parametrize("setting", [SeededShuffle(7), Priority(("agents-4",), 7)])
def test_collapsed_sender_order_survives_membership_changes(
    setting: SeededShuffle | Priority,
) -> None:
    def batch(names: list[str]) -> list[tuple[int, str]]:
        return order_inputs(
            [(t, name) for t in (3, 2) for name in names],
            setting=setting,
            receiver="agents-5",
            origin=lambda item: P(item[0]),
            sender=lambda item: item[1],
            emission=lambda _: (0,),
        )

    names = [f"agents-{n}" for n in range(1, 5)]
    full = batch(names)
    assert [t for t, _ in full] == [2] * 4 + [3] * 4
    for absent in names:
        assert batch([n for n in reversed(names) if n != absent]) == [
            item for item in full if item[1] != absent
        ]


@pytest.mark.parametrize("vary_seed", [False, True])
def test_shuffle_balances_every_rank(vary_seed: bool) -> None:
    names = ["A", "B", "C", "D"]
    counts = {name: [0] * 4 for name in names}
    for i in range(2048):
        seed, tick = (i, 7) if vary_seed else (7, i)
        for rank, name in enumerate(
            sender_order(SeededShuffle(seed), "R", P(tick), names)
        ):
            counts[name][rank] += 1
    # Expected count 512, standard deviation about 20.
    for ranks in counts.values():
        assert all(400 <= count <= 624 for count in ranks), counts
