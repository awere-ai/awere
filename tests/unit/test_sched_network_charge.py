"""Network time in the scheduler (S4 4.5.6, 4.8 item 7): the charge of a call from
its exchanges, the tightest bound, no eager calls, a charged end, the locked
concurrency limit of measured components, and `charge` in `run.committed`."""

from __future__ import annotations

from fractions import Fraction

import pytest

from awere.attempt.fold import Fold
from awere.attempt.records import COMMIT_RECORD_VERSION, written_version
from awere.logical_time.position import Position
from awere.schedule.engine import Scheduler
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    DurationSource,
    Output,
    Result,
    SchedulerError,
    ScheduleSpec,
    TimerSet,
)
from awere.schedule.network import (
    Exchange,
    charge,
    measured_time,
    recorded_charge,
    union_length,
)

S = 10**9


def test_union_and_groups() -> None:
    assert union_length([(0, 10), (5, 12), (20, 21)]) == 13
    live = [Exchange(wall=(0, 10 * S)), Exchange(wall=(0, 10 * S))]
    assert measured_time(live) == 10
    one = [Exchange(wall=(0, 10 * S), source="e1")] * 2
    two = [
        Exchange(wall=(0, 10 * S), source="e1"),
        Exchange(wall=(0, 10 * S), source="e2"),
    ]
    assert measured_time(one) == 10 and measured_time(two) == 20
    retry = [Exchange(wall=(0, 2 * S), source="e1"), Exchange(wall=(5 * S, 8 * S))]
    assert measured_time(retry) == 5 and measured_time(retry, live=False) == 2


def test_the_charge_is_exact_and_rounded_up_once() -> None:
    thirds = [Exchange(duration=Fraction(1, 3))] * 3
    assert charge(thirds, 10) == 10  # 1 s, not three times 4 ticks
    mixed = [Exchange(duration=Fraction(1, 10)), Exchange(wall=(0, 10 * S))]
    assert charge(mixed, 10) == 101
    assert charge([Exchange(wall=(0, 1))], 10) == 1
    assert charge([], 10) == 0
    with pytest.raises(ValueError, match="measured routes only"):
        recorded_charge(mixed, 10)
    with pytest.raises(ValueError):
        Exchange()


def _routed() -> Scheduler:
    a = ComponentDecl("A", routes=True)
    spec = ScheduleSpec(
        instances=(a, ComponentDecl("B")),
        connections=(Connection("A", "out", "B", "in"),),
    )
    return Scheduler(spec, {"A": [TimerSet("go", 0), TimerSet("t3", 3)]})


def test_an_instance_with_routes_gets_the_tightest_bound_and_no_eager_calls() -> None:
    scheduler = _routed()
    assert scheduler.bound_limit("A") == Position(0, 1)
    with pytest.raises(SchedulerError, match="outside the legal range"):
        scheduler.build_call("A", bound=Position(2, 0))
    request = scheduler.build_call("A")
    assert request.bound == 0
    scheduler.accept("A", Result(t_end=0), charge=5)
    # The timer at 3 fell inside the busy call: due at τ = (5, 0), time kept.
    assert scheduler.tau("A") == Position(5, 0)
    assert scheduler.next_event("A") == Position(5, 0)
    assert "A" not in {c.name for c in scheduler.eager_candidates()}


def test_a_charged_output_is_stamped_at_the_charged_end() -> None:
    scheduler = _routed()
    scheduler.build_call("A")
    commit = scheduler.accept(
        "A", Result(t_end=0, outputs=(Output("out", 1),)), charge=7
    )
    assert commit.t_end == 7 and commit.position == Position(7, 1)
    assert scheduler.tau("A") == Position(7, 1)


def test_only_a_call_with_routes_and_a_batch_has_a_charge() -> None:
    spec = ScheduleSpec(instances=(ComponentDecl("A"),))
    scheduler = Scheduler(spec, {"A": [TimerSet("go", 0)]})
    scheduler.build_call("A")
    with pytest.raises(SchedulerError, match="no network time"):
        scheduler.accept("A", Result(t_end=0), charge=1)


def test_the_concurrency_limit_holds_measured_calls_back() -> None:
    measured = DurationSource.MEASURED
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("M", duration=measured, concurrency_limit=1),
            ComponentDecl("N", duration=measured),
        )
    )
    scheduler = Scheduler(spec, {"M": [TimerSet("go", 0)], "N": [TimerSet("go", 0)]})
    assert scheduler.callable() == ("M", "N")
    scheduler.build_call("N")
    assert scheduler.callable() == ()
    with pytest.raises(SchedulerError, match="concurrency limit"):
        scheduler.build_call("M")
    scheduler.accept("N", Result(t_end=None), measured_duration=2)
    assert scheduler.callable() == ("M",)
    with pytest.raises(ValueError, match="concurrency limit"):
        ComponentDecl("D", concurrency_limit=1)


def test_the_committed_record_holds_a_charge_only_when_it_is_not_zero() -> None:
    spec = ScheduleSpec(
        instances=(ComponentDecl("A", routes=True), ComponentDecl("B")),
        connections=(Connection("A", "out", "B", "in"),),
    )
    fold = Fold.fresh(spec, {"A": [TimerSet("go", 0), TimerSet("t1", 1)]})
    made = fold.call("A", attempt="R:attempt-1")
    plain = fold.offer("A", Result(t_end=0), execution=made.request.execution)
    record = plain.records[0]
    assert record.payload["charge"] is None
    assert written_version(record) == COMMIT_RECORD_VERSION
    made = fold.call("A", attempt="R:attempt-1")
    charged = fold.offer(
        "A", Result(t_end=1), execution=made.request.execution, charge=4
    )
    record = charged.records[0]
    assert record.payload["charge"] == 4
    assert written_version(record) == COMMIT_RECORD_VERSION
    assert record.payload["position"] == [5, 1] and record.payload["tau"] == [5, 0]
