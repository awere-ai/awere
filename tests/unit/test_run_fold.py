"""`apply` completeness of the contract 1.0 journal (S7 7.8).

A seeded driver runs the scheduler property scenarios through `Fold`, the
operations the live controller uses, with random dispatch and completion orders.
The records it produces are then folded from the start with `apply`. The
properties:

- replay reproduces the live framework state record by record, and at the end;
- at every cut, the state equals `Scheduler.from_state` of the recorded state,
  and a fold continued from that state with the remaining records reaches the
  same end;
- a published checkpoint is verified by the fold (its state digest);
- a record that does not match is refused.
"""

from __future__ import annotations

import random
from collections.abc import Mapping

import pytest

from awere.attempt.fold import Fold, state_digest
from awere.attempt.records import (
    ATTEMPT_STARTED,
    CHECKPOINT_PUBLISHED,
    COMMIT,
    DROPPED,
    Record,
    RecordError,
)
from awere.base.canonical import canonical_bytes
from awere.schedule.engine import InstanceAdded
from awere.schedule.model import CallRequest, DurationSource, Result, ReturnViolation
from tests.support.fold_vectors import Driver, _parked_outputs
from tests.support.network_double import NetworkDouble
from tests.support.run_summary import trajectory_summary
from tests.support.schedule_harness import Component, Sdk
from tests.unit.test_sched_properties import FAMILIES, NETWORKED, Scenario

SEEDS = 30


def test_step_asserts_if_a_settle_would_record_no_progress_or_decisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = FAMILIES["graph"](1)
    fold = Fold.fresh(
        scenario.spec, {decl.name: [] for decl in scenario.spec.instances}
    )
    monkeypatch.setattr(fold.scheduler, "step_framework", lambda elapsed: None)
    drop = Record(
        DROPPED,
        {"id": "1", "receiver": "a", "effective": [0, 0], "reason": "receiver_ended"},
    )
    monkeypatch.setattr(fold, "_consequences", lambda mark, elapsed: [drop])
    with pytest.raises(AssertionError, match="settle.*progress"):
        fold.step()


class _Run:
    def __init__(self, scenario: Scenario, seed: int) -> None:
        self.scenario = scenario
        self.rng = random.Random(seed)
        self.network = NetworkDouble(10)
        """Network time of the `+net` families: the charge of each call (S4 4.5.6),
        journaled in `run.committed` and read back by the fold."""
        self.components: dict[str, Component] = {
            name: self._attach(c) for name, c in scenario.make().items()
        }
        self.initial = {
            name: c.initialize(scenario.spec.start_time)
            for name, c in self.components.items()
        }
        self.fold = Fold.fresh(scenario.spec, self.initial)
        self.records: list[Record] = [
            Record(ATTEMPT_STARTED, {"state_digest": self.fold.digest()})
        ]
        self.flights: dict[str, tuple[CallRequest, Result, int | None]] = {}
        self.to_initialize: list[InstanceAdded] = []
        self.durations = {n: list(d) for n, d in scenario.durations.items()}
        self.cuts: list[tuple[int, dict[str, object]]] = []

    def _attach(self, component: Component) -> Component:
        if isinstance(component, Sdk):
            component.network = self.network
        return component

    def _duration(self, name: str, request: CallRequest) -> int:
        if name in self.durations:
            return self.durations[name].pop(0)
        assert self.scenario.measured_duration is not None
        return self.scenario.measured_duration(name, request)

    def drive(self) -> None:
        fold = self.fold
        rng = self.rng
        workers = 1 + rng.randrange(4)
        for _ in range(100_000):
            while True:
                event, records = fold.step()
                self.records.extend(records)
                if event is None:
                    break
            if fold.scheduler.end is not None:
                return
            idle = not self.flights and not self.to_initialize
            if idle and rng.random() < 0.15:
                state = fold.state()
                self.cuts.append((len(self.records), state))
                self.records.append(
                    Record(
                        CHECKPOINT_PUBLISHED,
                        {"state_digest": state_digest(state, full=True)},
                    )
                )
            ready = [n for n in fold.scheduler.callable() if n not in self.flights]
            busy = len(self.flights) + len(self.to_initialize)
            if not ready and busy == 0:
                raise AssertionError("deadlock")
            if ready and busy < workers and (busy == 0 or rng.random() < 0.6):
                name = rng.choice(ready)
                made = fold.call(name, attempt="R:attempt-1")
                self.records.extend(made.records)
                duration = None
                if made.request.measured:
                    duration = self._duration(name, made.request)
                result = self.components[name].advance(made.request)
                self.flights[name] = (made.request, result, duration)
                continue
            options = [("call", n) for n in self.flights]
            options += [("init", str(i)) for i in range(len(self.to_initialize))]
            kind, target = rng.choice(options)
            if kind == "call":
                request, result, duration = self.flights.pop(target)
                offer = fold.offer(
                    target,
                    result,
                    execution=request.execution,
                    measured_duration=duration,
                    charge=self.network.settle(
                        request.execution, measured=request.measured
                    ),
                )
                self.records.extend(offer.records)
                assert offer.commit is not None, offer.violation
                self.to_initialize.extend(offer.commit.added)
            else:
                added = self.to_initialize.pop(int(target))
                component = self._attach(self.scenario.groups[added.group](added))
                self.components[added.instance] = component
                self.records.extend(
                    fold.initialize_instance(
                        added, component.initialize(added.add_time)
                    )
                )
        raise AssertionError("no end")


def _final(fold: Fold) -> bytes:
    return canonical_bytes(fold.scheduler.state(include_flights=True))


def _replay(scenario: Scenario, initial: Mapping, records: list[Record]) -> Fold:
    fold = Fold.fresh(scenario.spec, initial)
    for record in records:
        fold.apply(record)
    assert not fold.expected
    return fold


@pytest.mark.parametrize("family", sorted(NETWORKED))
def test_replay_from_the_start_reproduces_the_live_state(family: str) -> None:
    for seed in range(SEEDS):
        scenario = NETWORKED[family](seed)
        run = _Run(scenario, seed)
        run.drive()
        replayed = _replay(scenario, run.initial, run.records)
        assert _final(replayed) == _final(run.fold), (family, seed)
        assert trajectory_summary(replayed.trajectory()) == (
            trajectory_summary(run.fold.trajectory())
        )


@pytest.mark.parametrize("family", sorted(NETWORKED))
def test_state_at_every_cut_is_the_recorded_state(family: str) -> None:
    """from_state(recorded) continued with the remaining records ends the same."""
    for seed in range(SEEDS):
        scenario = NETWORKED[family](seed)
        run = _Run(scenario, seed)
        run.drive()
        for index, state in run.cuts:
            # S7B 7B.4 includes outputs from the selected prefix, even if they
            # settle between this cut and the eventual end decision.
            restored = Fold.from_state(scenario.spec, state).track(
                prior_commits=lambda index=index: run.records[:index]
            )
            assert restored.state() == state
            for record in run.records[index:]:
                restored.apply(record)
            assert _final(restored) == _final(run.fold), (family, seed, index)


def test_a_record_that_does_not_match_is_refused() -> None:
    scenario = FAMILIES["graph"](3)
    run = _Run(scenario, 3)
    run.drive()
    index = next(i for i, r in enumerate(run.records) if r.record_type == COMMIT)
    record = run.records[index]
    changed = dict(record.payload)
    changed["tau"] = [10**6, 0]
    with pytest.raises(RecordError):
        _replay(scenario, run.initial, [*run.records[:index], Record(COMMIT, changed)])
    # A checkpoint whose recorded state differs from the fold is refused.
    wrong = Record(CHECKPOINT_PUBLISHED, {"state_digest": "sha256:" + "0" * 64})
    with pytest.raises(RecordError):
        _replay(scenario, run.initial, [run.records[0], wrong])
    # A consequence that the fold did not produce, or a missing one, is refused.
    with pytest.raises(RecordError):
        _replay(scenario, run.initial, [run.records[0], Record(DROPPED, {"id": "x"})])


def test_measured_scenarios_are_covered() -> None:
    found = any(
        decl.duration is DurationSource.MEASURED
        for seed in range(SEEDS)
        for decl in FAMILIES["graph"](seed).spec.instances
    )
    assert found
    assert ReturnViolation  # the refusal path is covered by the controller tests


@pytest.mark.parametrize("remove", [False, True])
def test_removal_and_unparking_wait_for_the_named_settle(remove: bool) -> None:
    driver = Driver(_parked_outputs(remove=remove), seed=2, workers=2).run()
    replay = Fold.fresh(driver.spec, driver.initial)
    committed = False
    for record in driver.records:
        decision = record.payload.get("released")
        if decision:
            component = replay.scheduler._component("t-1")
            assert committed
            assert [item.id for item in component.parked] == decision
            assert component.status.value == "live"
        replay.apply(record)
        if record.record_type == COMMIT and record.payload["instance"] == "t-1":
            committed = True
            # Even an immediately deliverable output first parks at the commit.
            assert replay.scheduler._component("t-1").parked
        if decision:
            if remove:
                assert "t-1" not in replay.scheduler._components
            else:
                assert not replay.scheduler._component("t-1").parked
            break
    else:
        pytest.fail("the scenario produced no named release")
