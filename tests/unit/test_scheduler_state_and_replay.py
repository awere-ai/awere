"""Scheduler state retention, ordering, and journal replay."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import Any

import pytest

from awere.attempt.fold import Fold
from awere.attempt.records import (
    INITIALIZED,
    Record,
    RecordError,
    decode_timers,
    encode_timers,
    written_version,
)
from awere.base.canonical import canonical_bytes
from awere.logical_time.position import Position
from awere.schedule.engine import Scheduler
from awere.schedule.model import (
    INSTANCE,
    ComponentDecl,
    Connection,
    DurationSource,
    DynamicGroup,
    End,
    Output,
    PortKind,
    Result,
    ScheduleSpec,
    TimerSet,
    WakeOnTimers,
)
from awere.schedule.state import Status


def _spec() -> ScheduleSpec:
    return ScheduleSpec(
        instances=(
            ComponentDecl(
                "world",
                ports={
                    "change": PortKind.DYNAMIC_INSTANCE_REQUEST,
                    "changed": PortKind.DYNAMIC_INSTANCE_REPLY,
                },
            ),
        ),
        dynamic_instances=(
            DynamicGroup(
                "agents",
                ComponentDecl(INSTANCE, sampled=2),
                (Connection("world", "obs", INSTANCE, "obs"),),
                1,
                ("world",),
            ),
        ),
        end_time=100,
    )


def _manager(scheduler: Scheduler, outputs: Iterable[Output]) -> Any:
    request = scheduler.build_call("world")
    assert request.batch_position is not None
    commit = scheduler.accept(
        "world", Result(request.batch_position.t_ticks, outputs=tuple(outputs))
    )
    scheduler.settle()
    return commit


def _add(scheduler: Scheduler, timers: Iterable[TimerSet] = ()) -> str:
    commit = _manager(scheduler, [Output("change", {"kind": "add", "group": "agents"})])
    (added,) = commit.added
    scheduler.initialize_instance(added.instance, timers)
    return added.instance


def _remove(scheduler: Scheduler, instance: str) -> None:
    _manager(scheduler, [Output("change", {"kind": "remove", "instance": instance})])


@pytest.mark.parametrize("ended", [False, True])
def test_churn_forgets_instances_connections_and_limits_and_restores_counter(
    ended: bool,
) -> None:
    scheduler = Scheduler(_spec(), {"world": [TimerSet("go", 0)]})
    for number in range(1, 201):
        instance = _add(scheduler, (TimerSet("end", 0),) if ended else ())
        if ended:
            request = scheduler.build_call(instance)
            scheduler.accept(instance, Result(request.t, end=End("done")))
        assert instance == f"agents-{number}"
        _remove(scheduler, instance)
        state: Any = scheduler.state()
        assert set(state["components"]) == {"world"}
        assert state["dynamic_instances"] == []
        assert state["dynamic_instance_counts"] == {"agents": number}
        assert not scheduler._connections
        assert not scheduler._outgoing
        assert not scheduler._routes
        assert instance not in scheduler._limit_counts
        assert scheduler.status(instance) is Status.REMOVED
        scheduler.drain_journal()
        # A restore at every retirement also proves no tombstone is needed.
        scheduler = Scheduler.from_state(_spec(), state)
        assert scheduler.state() == state
    assert _add(scheduler) == "agents-201"


@pytest.mark.parametrize("same_result", [False, True])
def test_ended_instance_is_retired_after_removal(
    same_result: bool,
) -> None:
    scheduler = Scheduler(_spec(), {"world": [TimerSet("go", 0)]})
    commit = _manager(scheduler, [Output("change", {"kind": "add", "group": "agents"})])
    instance = commit.added[0].instance
    scheduler.initialize_instance(instance, [TimerSet("end", 0)])
    request = scheduler.build_call(instance)
    scheduler.accept(instance, Result(request.t, end=End("done")))
    assert scheduler.status(instance) is Status.ENDED
    if same_result:
        _manager(
            scheduler,
            [
                Output("change", {"kind": "remove", "instance": instance}),
                Output("obs", "same result"),
            ],
        )
        assert scheduler.journal.drops[-1].reason == ("receiver_removed")
    else:
        _remove(scheduler, instance)
    state: Any = scheduler.state()
    instances = "dynamic_instances"
    assert instance == "agents-1"
    assert instance not in state["components"]
    assert state[instances] == []
    assert state["dynamic_instance_counts"] == {"agents": 1}
    assert not scheduler._connections
    assert not scheduler._routes
    assert scheduler.journal.ends[0].component == instance
    restored = Scheduler.from_state(_spec(), state)
    for current in (scheduler, restored):
        current.drain_journal()
        _manager(current, [Output("obs", "late")])
        assert current.journal.drops[-1].reason == ("receiver_removed")
    assert scheduler.state() == restored.state()
    assert scheduler.journal.drops == restored.journal.drops


def test_ending_a_removed_busy_instance_drops_queued_and_late_inputs_the_same() -> None:
    base = _spec()
    group = base.dynamic_instances[0]
    spec = replace(
        base,
        dynamic_instances=(
            replace(
                group,
                instance=replace(group.instance, duration=DurationSource.MEASURED),
            ),
        ),
    )
    states = []
    drops = []
    for queued in (True, False):
        scheduler = Scheduler(spec, {"world": [TimerSet("go", 0)]})
        instance = _add(scheduler, (TimerSet("end", 0),))
        scheduler.build_call(instance)
        _remove(scheduler, instance)
        if queued:
            _manager(scheduler, [Output("obs", "late")])
        scheduler.accept(instance, Result(None, end=End("done")), measured_duration=1)
        scheduler.settle()
        if not queued:
            _manager(scheduler, [Output("obs", "late")])
        drops.append(scheduler.journal.drops)
        states.append(scheduler.state())
    assert states[0] == states[1]
    assert drops[0] == drops[1]
    assert len(drops[0]) == 1
    assert drops[0][0].reason == ("receiver_removed")


def test_ended_instance_retirement_replays_full_journal() -> None:
    from tests.support.fold_vectors import (
        Driver,
        _ended_then_removed,
        fold_case,
        vector_input,
    )

    driver = Driver(_ended_then_removed(), seed=19, workers=1)
    driver.run()
    document: Any = vector_input(driver)
    replay: Any = fold_case(document)
    assert replay == {"state": driver.fold.state(), "digest": driver.fold.digest()}
    assert "agents-1" not in replay["state"]["components"]
    records: Any = driver.records
    assert any(
        record.record_type == "run.committed"
        and record.payload["instance"] == "agents-1"
        and record.payload["result"]["end"]["outcome"] == "done"
        for record in records
    )
    drops = [record for record in driver.records if record.record_type == "run.dropped"]
    assert len(drops) == 3
    assert all(record.payload["reason"] == ("receiver_removed") for record in drops)


def test_retired_directed_and_broadcast_drops_survive_restore() -> None:
    scheduler = Scheduler(_spec(), {"world": [TimerSet("go", 3)]})
    retired = _add(scheduler)
    _remove(scheduler, retired)
    restored = Scheduler.from_state(_spec(), scheduler.state())
    for current in (scheduler, restored):
        current.drain_journal()
        _manager(
            current,
            [
                Output("obs", "broadcast"),
                Output("obs", "directed", receiver=retired),
                Output("change", {"kind": "remove", "instance": retired}),
            ],
        )
    assert scheduler.journal.drops == restored.journal.drops
    assert len(restored.journal.drops) == 2
    assert all(drop.reason == "receiver_removed" for drop in restored.journal.drops)
    assert all(drop.effective == Position(4, 0) for drop in restored.journal.drops)
    assert restored.journal.dynamic_instances[-1].reason == "unknown_instance"
    state: Any = restored.state()
    assert all(output.get("receiver") is None for output in state["feed"])
    assert scheduler.state() == restored.state()


def test_large_never_minted_directed_id_is_checked_without_integer_conversion() -> None:
    scheduler = Scheduler(_spec(), {"world": [TimerSet("go", 0)]})
    # Arbitrarily long valid decimal ids are future ids, not Python integer
    # conversions. They still pass the group's directed-connection check.
    receiver = "agents-" + "9" * 5000
    _manager(scheduler, [Output("obs", None, receiver=receiver)])
    assert not scheduler.journal.drops
    assert not scheduler.journal.outputs[-1].deliveries


def test_reply_to_a_retired_requester_uses_only_the_open_request_and_counter() -> None:
    world = _spec().instances[0]
    spec = ScheduleSpec(
        instances=(world, ComponentDecl("server", ports={"answer": PortKind.REPLY})),
        dynamic_instances=(
            DynamicGroup(
                "agents",
                ComponentDecl(INSTANCE, ports={"ask": PortKind.REQUEST}),
                (
                    Connection(INSTANCE, "ask", "server", "req"),
                    Connection("server", "answer", INSTANCE, "reply"),
                ),
                1,
                ("world",),
            ),
        ),
        end_time=100,
    )
    scheduler = Scheduler(spec, {"world": [TimerSet("go", 0)]})
    commit = _manager(scheduler, [Output("change", {"kind": "add", "group": "agents"})])
    instance = commit.added[0].instance
    scheduler.initialize_instance(instance, [TimerSet("ask", 0)])
    scheduler.build_call(instance)
    scheduler.accept(
        instance, Result(0, outputs=(Output("ask", None, request_id="r"),))
    )
    _remove(scheduler, instance)
    state: Any = scheduler.state()
    assert instance not in state["components"]
    restored = Scheduler.from_state(spec, scheduler.state())
    for current in (scheduler, restored):
        current.drain_journal()
        request = current.build_call("server")
        current.accept(
            "server",
            Result(0, outputs=(Output("answer", None, reply_to=request.inputs[0].id),)),
        )
        current.settle()
    assert scheduler.journal.drops == restored.journal.drops
    assert restored.journal.drops[-1].reason == "receiver_removed"
    assert scheduler.state() == restored.state()


def test_pending_and_held_sort_without_changing_call_order() -> None:
    spec = ScheduleSpec(instances=(ComponentDecl("sink"),), end_time=100)
    scheduler = Scheduler(spec)
    # Arrival order differs from both effective-position order and batch order.
    for sender, time in (("z", 3), ("y", 2), ("b", 1), ("a", 1)):
        scheduler._deliver(
            "sink",
            "in",
            sender=sender,
            emission=(0, 0),
            name="0",
            origin=Position(time, 0),
            value=sender,
        )
    scheduler._component("sink").held = scheduler._component(
        "sink"
    ).pending.remove_where(lambda item: item.sender in ("y", "z"))
    scheduler._component("sink").wake_on = WakeOnTimers()
    state: Any = scheduler.state()
    assert [item["sender"] for item in state["components"]["sink"]["pending"]] == [
        "a",
        "b",
    ]
    assert [item["sender"] for item in state["components"]["sink"]["held"]] == [
        "y",
        "z",
    ]
    restored = Scheduler.from_state(spec, state)
    left = scheduler.build_call("sink")
    right = restored.build_call("sink")
    assert [item.id for item in left.inputs] == [item.id for item in right.inputs]
    assert scheduler.state(include_flights=True) == restored.state(include_flights=True)
    for current in (scheduler, restored):
        current.accept("sink", Result(1, end=End("done")))
    assert scheduler.journal.drops == restored.journal.drops
    assert [drop.effective for drop in restored.journal.drops] == [
        Position(2, 0),
        Position(3, 0),
    ]


def test_initialization_timers_use_result_objects() -> None:
    timers = (TimerSet("go", 0),)
    encoded = encode_timers(timers)
    assert decode_timers(encoded) == timers
    with pytest.raises(RecordError):
        decode_timers([["go", 0]])
    spec = ScheduleSpec(instances=(ComponentDecl("a"),))
    source = Fold.fresh(spec, {"a": timers})
    record = Record(
        INITIALIZED, {"timers": {"a": encoded}, "state_digest": source.digest()}
    )
    replay = Fold.fresh(spec, {"a": decode_timers(encoded)})
    replay.apply(record)
    assert canonical_bytes(replay.state()) == canonical_bytes(source.state())
    assert written_version(record) == 1


def test_end_record_owns_after_end_information() -> None:
    from tests.support.fold_vectors import Driver, fold_case, vector_input
    from tests.support.vectors import load_vector_cases

    case = next(
        case.input
        for case in load_vector_cases("scheduling-1-v5.json")
        if case.name == "two-monitors-later-end-first"
    )
    driver = Driver(case)
    driver.run()
    ended = next(
        record for record in driver.records if record.record_type == "run.ended"
    )
    assert ended.payload["after_end"]
    assert "error" not in fold_case(vector_input(driver))


def test_the_fold_drives_a_scheduler_with_explicit_settling() -> None:
    spec = _spec()
    with pytest.raises(ValueError, match="journal_fold"):
        Fold(spec, Scheduler(spec))
    assert not Scheduler(spec).records_settles
    fold = Fold.fresh(spec, {"world": [TimerSet("go", 0)]})
    assert fold.scheduler.journal_fold and fold.scheduler.records_settles
    restored = Fold.from_state(spec, fold.state())
    assert restored.scheduler.journal_fold
    assert restored.scheduler.records_settles
    assert restored.scheduler.queued_inputs("agents-1") == ()
