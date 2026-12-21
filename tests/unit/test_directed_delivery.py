"""Directed delivery in the scheduling engine: `Output.receiver` (S3 3.3 item 5, S4 4.5.5)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import cast

import pytest

from awere.logical_time.position import Position
from awere.schedule.engine import Scheduler, Status
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    End,
    Output,
    PortKind,
    Result,
    ReturnViolation,
    ScheduleSpec,
    TimerSet,
    ViolationKind,
)
from awere.schedule.records import Trajectory
from tests.support.schedule_harness import (
    Executor,
    drive,
    executor_from_case,
    run_schedule,
    spec_from_json,
    summary,
)

type Json = dict[str, object]

IDLE: Json = {"rules": [{"on": {"any": True}, "do": {}}]}
ADD: Json = {"port": "pop", "value": {"kind": "add", "group": "t", "name": "a"}}
LOCK: Json = {
    "instances": {
        "W": {
            "ports": {
                "pop": "dynamic_instance_request",
                "pop-reply": "dynamic_instance_reply",
            }
        },
        "S": {},
        "R": {},
    },
    "connections": [["W", "obs", "R", "in"]],
    "dynamic_instances": [
        {
            "id": "t",
            "instance": {},
            "connections": [
                ["W", "obs", "$instance", "obs"],
                ["$instance", "act", "W", "act"],
                ["$instance", "act", "R", "in"],
                ["S", "obs", "$instance", "obs"],
            ],
            "max_instances": 9,
            "managers": ["W"],
        }
    ],
    "end_time": 50,
}
"""W adds members of `t`. S has no path from W, so it can run ahead of it."""


def timed(*rules: tuple[int, Sequence[Json]]) -> Json:
    """A behaviour with one timer per rule, which emits the outputs at that time."""
    return {
        "initial": [{"id": f"at{at}", "at": at} for at, _ in rules],
        "rules": [
            *(
                {"on": {"timer": f"at{at}"}, "do": {"emit": list(outputs)}}
                for at, outputs in rules
            ),
            {"on": {"any": True}, "do": {}},
        ],
    }


def to(receiver: str, value: object = "v", port: str = "obs") -> Json:
    return {"port": port, "value": value, "receiver": receiver}


def case(world: Json, sender: Json = IDLE, member: Json = IDLE) -> Json:
    return {
        "lock": LOCK,
        "behaviours": {"W": world, "S": sender, "R": IDLE},
        "dynamic_instances": {"t": member},
    }


def run(data: Json, schedule: Sequence[Sequence[object]] = ()) -> Executor:
    executor = executor_from_case(data)
    run_schedule(executor, schedule)
    drive(executor)
    return executor


def batches(executor: Executor, component: str) -> list[object]:
    """The values `component` received, in batch order."""
    found = cast(list[list[object]], summary(executor)["batches"])
    return [
        item[3]
        for line in found
        if line[0] == component
        for item in cast(list[list[object]], line[3])
    ]


def static_spec(max_messages: int | None = None) -> ScheduleSpec:
    """W sends on `out` to A and B; `twice` reaches A on two input ports."""
    return ScheduleSpec(
        instances=(
            ComponentDecl("W"),
            ComponentDecl("A"),
            ComponentDecl("B"),
            ComponentDecl("M", run_ending=True),
        ),
        connections=tuple(
            Connection(*c)
            for c in (
                ("W", "out", "A", "in"),
                ("W", "out", "B", "in"),
                ("W", "out", "M", "in"),
                ("W", "twice", "A", "x"),
                ("W", "twice", "A", "y"),
            )
        ),
        end_time=1000,
        max_messages=max_messages,
    )


def commit(s: Scheduler, *outputs: Output, at: int = 1) -> tuple[str, ...]:
    """W's call at `at` with `outputs`; the deliveries of the first output."""
    s.build_call("W")
    return s.accept("W", Result(t_end=at, outputs=outputs)).outputs[0].deliveries


# Delivery ----------------------------------------------------------------------------


def test_only_the_receiver_gets_the_input_and_the_others_get_no_call() -> None:
    s = Scheduler(static_spec(), {"W": [TimerSet("t", 1)]})
    deliveries = commit(s, Output("out", "v", receiver="A"))
    assert len(deliveries) == 1
    assert s.next_event("A") is not None
    assert s.next_event("B") is None and s.next_event("M") is None
    assert [i.value for i in s.build_call("A").inputs] == ["v"]


def test_a_member_receives_and_sends_directed_outputs() -> None:
    member_one: Json = {
        "rules": [
            {
                "on": {"port": "obs"},
                "do": {"emit": [to("R", "back", "act")]},
            },
            {"on": {"any": True}, "do": {}},
        ]
    }
    world = timed(
        (1, [ADD]),
        (2, [ADD]),
        (4, [to("t-2", "only two")]),
    )
    executor = run(case(world, member=member_one))
    assert batches(executor, "t-2") == ["only two"]
    assert batches(executor, "t-1") == []
    # The member's directed output reaches R, not W, which is connected too.
    assert batches(executor, "R") == ["back"]
    assert batches(executor, "W").count("back") == 0


def test_two_connections_to_one_receiver_make_two_inputs() -> None:
    s = Scheduler(static_spec(), {"W": [TimerSet("t", 1)]})
    assert len(commit(s, Output("twice", "v", receiver="A"))) == 2
    assert sorted(i.port for i in s.build_call("A").inputs) == ["x", "y"]


def test_emission_order_and_input_ids_are_those_of_fan_out() -> None:
    def ids(*outputs: Output) -> list[tuple[str, object]]:
        s = Scheduler(static_spec(), {"W": [TimerSet("t", 1)]})
        commit(s, *outputs)
        return [(i.id, i.value) for i in s.build_call("A").inputs]

    directed = ids(
        Output("out", 1, receiver="A"),
        Output("out", 2, receiver="A"),
        Output("out", 3, receiver="A"),
    )
    assert [value for _, value in directed] == [1, 2, 3]
    assert directed == ids(Output("out", 1), Output("out", 2), Output("out", 3))


def test_a_batch_has_the_order_of_fan_out() -> None:
    def order(directed: bool) -> list[object]:
        receiver = {"receiver": "R"} if directed else {}
        lock: Json = {
            "instances": {name: {} for name in ("P", "Q", "S", "R", "T")},
            "connections": [
                [sender, "out", receiver_name, "in"]
                for sender in ("P", "Q", "S")
                for receiver_name in ("R", "T")
            ],
            "same_instant_order": {"seeded_shuffle": 11},
            "end_time": 10,
        }
        behaviours = {
            sender: timed((1, [{"port": "out", "value": sender, **receiver}]))
            for sender in ("P", "Q", "S")
        }
        executor = run(
            {"lock": lock, "behaviours": {**behaviours, "R": IDLE, "T": IDLE}}
        )
        return batches(executor, "R")

    assert sorted(cast(list[str], order(True))) == ["P", "Q", "S"]
    assert order(True) == order(False)


# Ended and removed receivers ---------------------------------------------------------


def test_an_ended_receiver_is_journaled_as_for_fan_out() -> None:
    s = Scheduler(static_spec(), {"W": [TimerSet("t", 2)], "A": [TimerSet("a", 1)]})
    s.build_call("A")
    s.accept("A", Result(t_end=1, end=End("done")))
    commit(s, Output("out", "v", receiver="A"), at=2)
    (drop,) = s.journal.drops
    assert (drop.receiver, drop.reason) == ("A", "receiver_ended")


def test_a_removed_receiver_is_journaled_as_for_fan_out() -> None:
    remove: Json = {"port": "pop", "value": {"kind": "remove", "instance": "t-1"}}
    world = timed((1, [ADD]), (2, [remove]), (9, [to("t-1")]))
    assert ["t-1", [9, 1], "receiver_removed"] in cast(
        list[object], summary(run(case(world)))["drops"]
    )


def test_an_output_committed_before_the_remove_at_or_after_it_is_dropped() -> None:
    """S commits at 5 before W's remove at 3 commits: the input is dropped there."""
    remove: Json = {"port": "pop", "value": {"kind": "remove", "instance": "t-1"}}
    data = case(timed((1, [ADD]), (3, [remove])), timed((5, [to("t-1")])))
    schedule = [
        ["call", "W"],
        ["accept", "W"],
        ["init", "t-1"],
        ["call", "S"],
        ["accept", "S"],
    ]
    executor = run(data, schedule)
    assert ["t-1", [5, 1], "receiver_removed"] in cast(
        list[object], summary(executor)["drops"]
    )
    assert summary(executor) == summary(run(data))


# The check at commit -----------------------------------------------------------------


def population_scheduler() -> Scheduler:
    return Scheduler(spec_from_json(LOCK), {"W": [TimerSet("t", 1)]})


@pytest.mark.parametrize(
    "receiver",
    [
        "nobody",
        "awere",
        "S",  # an instance with no connection from the port
        "RUN:t-1",
        "t-0",
        "t-07",
        "t-٣",
        "t-",
        "t-1x",
        "other-1",
        "t",
    ],
)
def test_a_receiver_without_a_connection_is_a_violation(receiver: str) -> None:
    s = population_scheduler()
    s.build_call("W")
    tau = s.tau("W")
    with pytest.raises(ReturnViolation) as caught:
        s.accept("W", Result(t_end=1, outputs=(Output("obs", 1, receiver=receiver),)))
    assert caught.value.kind is ViolationKind.OUTPUT_RECEIVER_UNKNOWN
    assert s.journal.outputs == [] and s.tau("W") == tau


def test_a_template_not_connected_from_the_port_is_a_violation() -> None:
    s = population_scheduler()
    s.build_call("W")
    with pytest.raises(ReturnViolation) as caught:
        s.accept("W", Result(t_end=1, outputs=(Output("x", 1, receiver="t-1"),)))
    assert caught.value.kind is ViolationKind.OUTPUT_RECEIVER_UNKNOWN


@pytest.mark.parametrize(
    ("kind", "output"),
    [
        (PortKind.REQUEST, Output("p", 1, request_id="q", receiver="A")),
        (PortKind.REPLY, Output("p", 1, reply_to="i", receiver="A")),
        (
            PortKind.DYNAMIC_INSTANCE_REQUEST,
            Output("p", {"kind": "remove", "instance": "m"}, receiver="A"),
        ),
        (PortKind.DYNAMIC_INSTANCE_REPLY, Output("p", 1, receiver="A")),
    ],
)
def test_a_receiver_on_a_port_that_is_not_plain_is_a_violation(
    kind: PortKind, output: Output
) -> None:
    connections = {
        PortKind.REQUEST: (
            Connection("W", "p", "A", "in"),
            Connection("A", "back", "W", "in"),
        ),
        PortKind.REPLY: (),
    }.get(kind, (Connection("W", "p", "A", "in"),))
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("W", ports={"p": kind}),
            ComponentDecl("A", ports={"back": PortKind.REPLY}),
        ),
        connections=connections,
    )
    s = Scheduler(spec, {"W": [TimerSet("t", 1)]})
    s.build_call("W")
    with pytest.raises(ReturnViolation) as caught:
        s.accept("W", Result(t_end=1, outputs=(output,)))
    assert caught.value.kind is ViolationKind.OUTPUT_RECEIVER_NOT_ALLOWED


# Commit order ------------------------------------------------------------------------

FIRST_THE_SENDER = [["call", "S"], ["accept", "S"]]
FIRST_THE_ADD = [["call", "W"], ["accept", "W"], ["init", "t-1"]]


@pytest.mark.parametrize("schedule", [FIRST_THE_SENDER, FIRST_THE_ADD])
def test_a_predicted_member_gets_the_input_whatever_the_order_of_commits(
    schedule: list[list[object]],
) -> None:
    data = case(timed((1, [ADD])), timed((5, [to("t-1", "early")])))
    executor = run(data, schedule)
    assert batches(executor, "t-1") == ["early"]
    assert summary(executor) == summary(run(data, FIRST_THE_ADD))
    assert summary(executor)["violations"] == {}


@pytest.mark.parametrize("schedule", [FIRST_THE_SENDER, FIRST_THE_ADD])
def test_a_member_before_its_activation_gets_nothing_whatever_the_order(
    schedule: list[list[object]],
) -> None:
    data = case(timed((5, [ADD])), timed((1, [to("t-1", "too early")])))
    executor = run(data, schedule)
    assert batches(executor, "t-1") == []
    assert summary(executor) == summary(run(data, FIRST_THE_SENDER))
    lines = cast(list[list[object]], summary(executor)["outputs"])
    assert [line[4] for line in lines if len(line) > 4] == ["t-1"]


def test_an_id_that_never_comes_to_exist_stays_silent() -> None:
    executor = run(case(timed((1, [ADD])), timed((5, [to("t-9", "lost")]))))
    outcome = summary(executor)
    assert outcome["violations"] == {}
    assert outcome["drops"] == []
    assert batches(executor, "t-1") == []
    (record,) = [o for o in executor.journal().outputs if o.value == "lost"]
    assert record.receiver == "t-9" and record.deliveries == ()
    assert executor.scheduler.state()["feed"] == []
    document = Trajectory.of(executor.journal(), executor.scheduler.end).to_json()
    (exported,) = [
        o
        for o in cast(list[Mapping[str, object]], document["outputs"])
        if o["value"] == "lost"
    ]
    assert exported["receiver"] == "t-9" and exported["deliveries"] == []


def test_directed_feed_survives_restore_and_is_pruned_after_delivery() -> None:
    data = case(timed((3, [ADD]), (7, [])), timed((5, [to("t-1", "kept")])))
    executor = executor_from_case(data)
    run_schedule(executor, FIRST_THE_SENDER)
    state = executor.scheduler.state()
    (entry,) = cast(list[Mapping[str, object]], state["feed"])
    assert state["version"] == 1 and entry["receiver"] == "t-1"
    executor.scheduler = Scheduler.from_state(executor.spec, state)
    assert executor.scheduler.state() == state
    drive(executor)
    assert batches(executor, "t-1") == ["kept"]
    assert not executor.scheduler.state()["feed"]
    assert executor.scheduler.state()["version"] == 1


def test_a_state_version_5_is_refused() -> None:
    s = Scheduler(static_spec())
    with pytest.raises(Exception, match="reads version 1"):
        Scheduler.from_state(static_spec(), {**s.state(), "version": 0})


def test_directed_outputs_stay_out_of_the_feed_when_the_receiver_is_known() -> None:
    world = timed((1, [ADD]), (3, [to("R", "static"), to("t-1", "minted")]))
    executor = executor_from_case(case(world))
    run_schedule(executor, FIRST_THE_ADD)
    s = executor.scheduler
    # The reply of the add, then the directed outputs at 3.
    run_schedule(executor, [["call", "W"], ["accept", "W"]] * 2)
    assert [o.value for o in s.journal.outputs][-2:] == ["static", "minted"]
    assert s._feed[("W", "obs")] == []  # noqa: SLF001
    assert s.state()["version"] == 1


def test_a_new_member_never_gets_another_members_directed_output() -> None:
    world = timed((1, [ADD]), (2, [ADD]))
    executor = run(case(world, timed((5, [to("t-1", "one"), to("t-2", "two")]))))
    assert batches(executor, "t-1") == ["one"]
    assert batches(executor, "t-2") == ["two"]


def test_a_new_member_does_not_get_a_feed_entry_for_a_later_member() -> None:
    world = timed((3, [ADD]), (4, [ADD]))
    executor = executor_from_case(
        case(
            world,
            timed((5, [to("t-2", "two"), {"port": "obs", "value": "all"}])),
        )
    )
    run_schedule(executor, FIRST_THE_SENDER)
    drive(executor)
    assert batches(executor, "t-1") == ["all"]
    assert batches(executor, "t-2") == ["two", "all"]


# Limits and safe time ----------------------------------------------------------------


def test_max_messages_counts_one_per_directed_output() -> None:
    s = Scheduler(static_spec(max_messages=2), {"W": [TimerSet("t", 1)]})
    commit(
        s,
        Output("out", 1, receiver="A"),
        Output("out", 2, receiver="B"),
        Output("out", 3, receiver="A"),
    )
    assert any(end.condition == "max_messages" for end in s._pending_ends)  # noqa: SLF001


def test_safe_times_are_those_of_fan_out() -> None:
    directed = Scheduler(static_spec(), {"W": [TimerSet("t", 1)]})
    fanned = Scheduler(static_spec(), {"W": [TimerSet("t", 1)]})
    for name in ("W", "A", "B", "M"):
        assert directed.safe_time(name) == fanned.safe_time(name)
    # The monitor has the input either way: its run-ending term is the same.
    commit(directed, Output("out", 1, receiver="M"))
    commit(fanned, Output("out", 1))
    for name in ("W", "A", "B", "M"):
        assert directed.safe_time(name) == fanned.safe_time(name)


def test_routing_does_not_scan_the_connections_of_the_port() -> None:
    scans = 0

    class Counting(list[Connection]):
        def __iter__(self):  # noqa: ANN204
            nonlocal scans
            scans += 1
            return super().__iter__()

    s = Scheduler(static_spec(), {"W": [TimerSet("t", 1)]})
    s._outgoing[("W", "out")] = Counting(s._outgoing[("W", "out")])  # noqa: SLF001
    commit(s, Output("out", 1, receiver="A"))
    assert scans == 0
    s = Scheduler(static_spec(), {"W": [TimerSet("t", 1)]})
    s._outgoing[("W", "out")] = Counting(s._outgoing[("W", "out")])  # noqa: SLF001
    commit(s, Output("out", 1))
    assert scans == 1


def test_a_removed_member_stays_routable() -> None:
    """S3 3.3: retirement forgets routes, but directed inputs still get a drop."""
    remove: Json = {"port": "pop", "value": {"kind": "remove", "instance": "t-1"}}
    executor = executor_from_case(case(timed((1, [ADD]), (2, [remove]), (9, []))))
    run_schedule(
        executor,
        [
            *FIRST_THE_ADD,
            ["call", "W"],
            ["accept", "W"],  # add reply
            ["call", "W"],
            ["accept", "W"],  # remove request
            ["call", "W"],
            ["accept", "W"],  # remove reply
        ],
    )
    executor.settle()
    s = executor.scheduler
    assert s.status("t-1") is Status.REMOVED
    state = s.state()
    assert "t-1" not in cast(Mapping[str, object], state["components"])
    assert state["dynamic_instances"] == []
    assert state["dynamic_instance_counts"] == {"t": 1}
    restored = Scheduler.from_state(executor.spec, state)
    assert restored.state() == state
    # Resume at the next timer with an actual call: no retained routing entry may
    # be necessary to validate or deliver to the retired id.
    restored.build_call("W")
    committed = restored.accept(
        "W",
        Result(
            9,
            outputs=(
                Output("obs", "directed", receiver="t-1"),
                Output("obs", "broadcast"),
            ),
        ),
    )
    assert committed.outputs[0].receiver == "t-1"
    assert committed.outputs[0].deliveries == ("in:9.1:W:0:t-1:obs",)
    assert [
        (drop.input_id, drop.receiver, drop.effective, drop.reason)
        for drop in restored.journal.drops
    ] == [
        ("in:9.1:W:0:t-1:obs", "t-1", Position(9, 1), "receiver_removed"),
        ("in:9.1:W:1:t-1:obs", "t-1", Position(9, 1), "receiver_removed"),
    ]
    assert "t-1" not in restored.callable()
    assert "t-1" not in cast(Mapping[str, object], restored.state()["components"])
