"""`apply` for contract 1.0: the scheduler operations a journal records (S7 7.8).

`Fold` holds the framework state of one attempt in a `Scheduler`. The live
controller changes it only through the operations below; each returns the
records that describe it: the causal record, then its consequences. `apply`
re-executes the operation that a causal record names with the recorded
parameters, never re-deciding anything, and checks the result against the
record; a consequence record is checked against what the fold produced; a
control record changes nothing. The live path and replay therefore run the
same code (S7 7.8.3-7.8.4), and the framework state at any cut equals
`Scheduler.from_state` of the state recorded there.

After every operation the fold calls `Scheduler.settle` for frontier limits and
pruning. Dynamic removals and parked releases are decisions at explicit settle
events: the live fold chooses them (`Scheduler.decide_settle`), and replay applies
their lists without recomputing safe times (`Scheduler.apply_settle`, S7B 7B.3).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import chain
from typing import Protocol, cast

from awere.attempt.records import (
    CALL,
    CHECKPOINT_PUBLISHED,
    COMMIT,
    DROPPED,
    DYNAMIC_INSTANCE,
    FRAMEWORK_EVENT,
    INSTANCE_INITIALIZED,
    PENDING_END,
    RECORDING_SELECTED,
    REJECTED,
    RUN_ENDED,
    STOP,
    VIOLATION,
    Record,
    RecordError,
    RecordKind,
    base_execution,
    decode_result,
    decode_timers,
    encode_result,
    encode_timers,
    framework_event_problem,
    pos,
    record_type,
    result_digest,
    unpos,
    value_digest,
)
from awere.base.digest import canonical_digest
from awere.logical_time.position import Position
from awere.schedule.changes import ChangeCheck
from awere.schedule.engine import (
    Bound,
    Commit,
    FrameworkEvent,
    InstanceAdded,
    Scheduler,
)
from awere.schedule.model import (
    CallRequest,
    PortKind,
    RecordedDigest,
    Result,
    ReturnViolation,
    SchedulerError,
    SchedulerInvariantError,
    ScheduleSpec,
    TimerSet,
)
from awere.schedule.records import Journal, Trajectory
from awere.schedule.safetime import GraphView
from awere.schedule.state import LastCall


def comparable(state: Mapping[str, object], *, full: bool) -> object:
    """A framework state in the form two folds compare.

    Under digest recording (`full` false) every message value is replaced by its
    digest, because the journal keeps digests only (S7 7.6.1 item 6); pending
    messages of a checkpoint are exact (S7 7.6.2) and compare by digest.
    """
    if full:
        return state

    def items(values: object) -> list[object]:
        result: list[object] = []
        for item in cast(Sequence[Mapping[str, object]], values):
            copy = dict(item)
            if "value" in copy:
                copy["value_digest"] = value_digest(copy.pop("value"))
            result.append(copy)
        return result

    copy = dict(state)
    components: dict[str, object] = {}
    for name, value in cast(
        Mapping[str, Mapping[str, object]], state["components"]
    ).items():
        component = dict(value)
        component["pending"] = items(value["pending"])
        component["held"] = items(value["held"])
        if "parked" in value:
            component["parked"] = items(value["parked"])
        components[name] = component
    copy["components"] = components
    copy["feed"] = items(state["feed"])
    return copy


def state_digest(state: Mapping[str, object], *, full: bool) -> str:
    return canonical_digest(comparable(state, full=full))


@dataclass(frozen=True, slots=True)
class Offer:
    """A result offered to the scheduler: committed, or refused by a check."""

    commit: Commit | None
    violation: ReturnViolation | None
    records: tuple[Record, ...]


@dataclass(frozen=True, slots=True)
class CallMade:
    """A call the fold built: the request (with the wire execution id) and records."""

    request: CallRequest
    records: tuple[Record, ...]


class TrackedJournal(Protocol):
    """Where a tracking fold reads its records back (the attempt's journal)."""

    def position(self) -> int:
        """The sequence of the latest record written."""
        ...

    def since(self, position: int) -> Iterable[Record]:
        """The records written after `position`, in order."""
        ...


class Fold:
    """The framework state of one attempt and the operations that change it.

    Args:
        spec: the scheduling spec of the attempt.
        scheduler: the state to continue from, made for a journal fold
            (`journal_fold=True`, as `fresh` and `from_state` make it).
        full: whether messages are recorded in full (S7 7.6.1).
        full_ports: output ports recorded in full whatever the level: the
            dynamic-instance ports, whose values the framework interprets.
    """

    def __init__(
        self,
        spec: ScheduleSpec,
        scheduler: Scheduler,
        *,
        full: bool = True,
        keep: bool = True,
    ) -> None:
        if not scheduler.journal_fold:
            raise ValueError("a fold drives a scheduler made with journal_fold=True")
        self.spec = spec
        self.scheduler = scheduler
        self.full = full
        self.kept: Journal | None = Journal() if keep else None
        """The scheduler's records of this fold, when kept (`records`); a live
        run keeps them in the run's journal only, so memory stays flat."""
        self._kept_outputs: dict[tuple[Position, str, int], int] = {}
        self._late: list[tuple[tuple[Position, str, int], str]] = []
        """Late deliveries to outputs that `drain_kept` already handed over."""
        self.expected: deque[Record] = deque()
        self.calls: dict[str, CallRequest] = {}
        """The request of each call in flight, by instance (wire execution ids)."""
        self.pending_adds: dict[str, InstanceAdded] = {}
        """Add descriptions awaiting their initialization record."""
        self.last_request: dict[str, CallRequest] = {}
        """The latest request built for each instance (kept after its commit)."""
        self.reissue: dict[str, Mapping[str, object]] = {}
        """Calls open at a failure-boundary cut this fold started from, by base
        execution id: their `run.called` payloads. When the same attempt later
        commits such a call, the fold makes the call first (see `apply`)."""
        self.base: dict[str, object] | None = None
        self._base_calls: dict[str, LastCall | None] = {}
        self.tracked: list[Record] | None = None
        self.source: TrackedJournal | None = None
        """When set, the records since `base` are read back from the journal
        instead of being kept in memory (they are spilled to the store)."""
        self._prior_commits: Callable[[], Iterable[Record]] | None = None
        self.base_position = 0
        self.batch_ids: dict[str, str] = {}
        """The scheduler's own execution id (the id of the call's batch record)
        of each call in flight, by the call's wire execution id."""
        self.left_out: set[str] = set()
        """The batch execution ids of the calls a failure-boundary end left
        out: their batches are not part of the trajectory."""

    # Construction ---------------------------------------------------------------

    @classmethod
    def fresh(
        cls,
        spec: ScheduleSpec,
        initial: Mapping[str, Iterable[TimerSet]],
        *,
        full: bool = True,
        keep: bool = True,
    ) -> Fold:
        scheduler = Scheduler(spec, initial, journal_fold=True)
        fold = cls(spec, scheduler, full=full, keep=keep)
        fold.scheduler.settle()
        return fold

    @classmethod
    def from_state(
        cls,
        spec: ScheduleSpec,
        state: Mapping[str, object],
        *,
        full: bool = True,
        keep: bool = True,
    ) -> Fold:
        scheduler = Scheduler.from_state(spec, state, journal_fold=True)
        fold = cls(spec, scheduler, full=full, keep=keep)
        fold.scheduler.settle()
        return fold

    def track(
        self,
        journal: TrackedJournal | None = None,
        *,
        prior_commits: Callable[[], Iterable[Record]] | None = None,
    ) -> Fold:
        """Keep the state at this point and every later record, for `rebuild`.

        With a `journal`, the later records are not kept in memory: `rebuild`
        reads them back from the journal, so memory does not grow with the
        number of records since the last checkpoint. `prior_commits` supplies
        commits inherited from the effective history of a restored attempt.
        """
        self.base = self.scheduler.state()
        self._base_calls = self.scheduler.last_calls()
        self.source = journal
        self._prior_commits = prior_commits
        if journal is None:
            self.tracked = []
        else:
            self.tracked = None
            self.base_position = journal.position()
        return self

    def rebase(self) -> None:
        """Move the tracked base to the current state (no call may be in flight)."""
        if self.base is None:
            return
        self.base = self.scheduler.state()
        self._base_calls = self.scheduler.last_calls()
        if self.source is not None:
            self.base_position = self.source.position()
        else:
            self.tracked = []

    def note(self, records: Iterable[Record]) -> None:
        """Track records the live path produced (in memory only without a journal)."""
        for record in records:
            self._recording_record(record)
            if self.tracked is not None:
                self.tracked.append(record)

    def _recording_record(self, record: Record) -> None:
        """Apply a selection before its reply can be released."""
        if record.record_type == RECORDING_SELECTED:
            self.scheduler.record_answer(
                cast(str, record.payload.get("cursor", record.payload["route"])),
                cast(int, record.payload.get("position", record.payload["entry"])),
            )

    def rebuild(self, excluded: frozenset[str]) -> Fold:
        """The state without the open calls `excluded`: a failure-boundary cut.

        The tracked records are folded again from the tracked base, leaving out
        the `run.called` records of the excluded calls (S10 10.3 item 4). A call
        without a commit only changed its own component's pending items and
        flight, so the other records fold the same.
        """
        if self.base is None:
            raise RecordError("the fold does not track its records")
        records: Iterable[Record]
        if self.source is not None:
            records = self.source.since(self.base_position)
        else:
            assert self.tracked is not None
            records = self.tracked
        fold = Fold.from_state(self.spec, self.base, full=self.full, keep=False)
        fold.scheduler.inherit_last_calls(self._base_calls)
        fold.reissue = dict(self.reissue)
        for record in records:
            if record.record_type == CHECKPOINT_PUBLISHED:
                # Publications are checked by ordinary replay at their own cut.
                # This hypothetical prefix excludes a different set of calls;
                # comparing an earlier publication here would compare two cuts.
                fold._require_no_expected(record)
                continue
            fold.apply(record, excluded=excluded)
        return fold

    def state(self) -> dict[str, object]:
        """The portable framework state; no call may be in flight."""
        return self.scheduler.state()

    def digest(self) -> str:
        return state_digest(self.scheduler.state(), full=self.full)

    def _full_ports(self, name: str) -> frozenset[str]:
        decl = self.scheduler.declaration(name)
        return frozenset(
            port
            for port, kind in decl.ports.items()
            if kind
            in (PortKind.DYNAMIC_INSTANCE_REQUEST, PortKind.DYNAMIC_INSTANCE_REPLY)
        )

    # Consequences -----------------------------------------------------------------

    def _flush(self) -> None:
        """Take the scheduler's records of the last operation (bounded memory)."""
        drained = self.scheduler.drain_journal()
        kept = self.kept
        if kept is None:
            return
        for output in drained.outputs:
            self._kept_outputs[output.key()] = len(kept.outputs)
            kept.outputs.append(output)
        for key, identifier in drained.late_deliveries:
            index = self._kept_outputs.get(key)
            if index is None:
                self._late.append((key, identifier))
                continue
            record = kept.outputs[index]
            kept.outputs[index] = replace(
                record, deliveries=(*record.deliveries, identifier)
            )
        kept.batches.extend(drained.batches)
        kept.drops.extend(drained.drops)
        kept.ends.extend(drained.ends)
        kept.dynamic_instances.extend(drained.dynamic_instances)
        kept.cuts.extend(drained.cuts)
        kept.timer_cancels_unknown.extend(drained.timer_cancels_unknown)

    def records(self) -> Journal:
        """The scheduler's records of this fold so far (a kept fold only)."""
        if self.kept is None:
            raise RecordError("this fold keeps its records in the run's journal only")
        self._flush()
        return self.kept

    def drain_kept(
        self,
    ) -> tuple[Journal, list[tuple[tuple[Position, str, int], str]]]:
        """Hand over the records kept so far and keep none, so that memory stays flat.

        Also returns the late deliveries (output key, input id) to outputs that an
        earlier call handed over: the caller applies them to those outputs.
        """
        journal = self.records()
        late, self._late = self._late, []
        self.kept = Journal()
        self._kept_outputs.clear()
        return journal, late

    def trajectory(self) -> Trajectory:
        """The position-ordered trajectory of this fold (a kept fold only)."""
        return Trajectory.of(self.records(), self.scheduler.end)

    def _mark(self) -> tuple[int, int, int, bool]:
        self._flush()
        journal = self.scheduler.journal
        return (
            len(journal.drops),
            len(journal.dynamic_instances),
            len(self.scheduler.pending_ends),
            self.scheduler.end is not None,
        )

    def _consequences(
        self, mark: tuple[int, int, int, bool], elapsed: Mapping[str, int]
    ) -> list[Record]:
        self.scheduler.settle(elapsed)
        drops, dynamic_instances, ends, ended = mark
        journal = self.scheduler.journal
        result: list[Record] = []
        for drop in journal.drops[drops:]:
            result.append(Record(DROPPED, drop.to_json()))
        for entry in journal.dynamic_instances[dynamic_instances:]:
            result.append(Record(DYNAMIC_INSTANCE, entry.to_json()))
        for end in self.scheduler.pending_ends[ends:]:
            result.append(Record(PENDING_END, end.to_json()))
        record = self.scheduler.end
        if record is not None and not ended:
            cutoff = record.cutoff
            if cutoff is not None:
                record = self.scheduler.include_after_end(self._outputs_after(cutoff))
            result.append(Record(RUN_ENDED, record.to_json()))
        return result

    def _outputs_after(self, cutoff: Position) -> Iterable[tuple[str, Position, int]]:
        prior = () if self._prior_commits is None else self._prior_commits()
        # _mark drained the scheduler's journal. In a kept, in-memory fold its
        # index still covers the outputs that settled before the end was known.
        if self.source is None:
            for position, sender, emission in self._kept_outputs:
                if position > cutoff:
                    yield sender, position, emission
        # A persistent fold rereads its commits once at the end. In either
        # case a restored attempt also needs the selected prefix (S7B 7B.4).
        for record in chain(prior, () if self.source is None else self.source.since(0)):
            if record.record_type == COMMIT:
                p = record.payload
                position = unpos(p["position"])
                if position is not None and position > cutoff:
                    # There is one delivery list for each output in emission order.
                    for emission in range(len(cast(Sequence[object], p["deliveries"]))):
                        yield cast(str, p["instance"]), position, emission

    # Operations -------------------------------------------------------------------

    def call(
        self,
        name: str,
        execution: str | None = None,
        *,
        bound: Position | None | Bound = Bound.DEFAULT,
        eager_bound: Position | None = None,
        elapsed: Mapping[str, int] | None = None,
        attempt: str = "",
        view: GraphView | None = None,
    ) -> CallMade:
        """Build a call (S4 4.5.3) and the record of the decision.

        The wire execution id is the scheduler's id prefixed with the attempt
        (S5 5.7.2) unless `execution` gives it. `view` is the scheduler's view of
        the current state with `elapsed`, when the caller has it (`build_call`).
        """
        elapsed = dict(elapsed or {})
        mark = self._mark()
        if eager_bound is not None:
            request = self.scheduler.build_eager_call(
                name, eager_bound, elapsed=elapsed
            )
        else:
            request = self.scheduler.build_call(
                name, bound=bound, elapsed=elapsed, view=view
            )
        wire = execution or (
            f"{attempt}:{request.execution}" if attempt else request.execution
        )
        self.batch_ids[base_execution(wire)] = request.execution
        request = replace(request, execution=wire)
        self.calls[name] = request
        self.last_request[name] = request
        record = Record(
            CALL,
            {
                "execution": wire,
                "instance": name,
                "eager": request.batch_position is None,
                "t": request.t,
                "batch": pos(request.batch_position),
                "bound": pos(request.bound_position),
                "timers": [timer.id for timer in request.timers],
                "inputs": [item.id for item in request.inputs],
                "elapsed": dict(sorted(elapsed.items())),
            },
        )
        return CallMade(request, (record, *self._consequences(mark, elapsed)))

    def offer(
        self,
        name: str,
        result: Result,
        *,
        execution: str,
        measured_duration: int | None = None,
        elapsed: Mapping[str, int] | None = None,
        charge: int = 0,
        round_trip: int | None = None,
        task_steps: tuple[str, ...] | None = None,
    ) -> Offer:
        """Check a result (S4 4.5.5) and commit it, or record its refusal.

        `charge` is the network time of the call in ticks (S4 4.5.6 item 7); the
        committed record holds it only when it is not zero, so the fold never
        measures again. `round_trip` is the connection's round-trip estimate in
        nanoseconds (S7B 7B.3). The fold ignores it.
        `task_steps` are the tasks that ran in the call (S5 5.7.2), kept for the
        replay lists of checkpoints (S7 7.12.5); the fold ignores them too.

        A refused result is not committed, the call stays in flight and the
        violation is counted (S10 10.7); the refusal is a causal record because
        the count is framework state.
        """
        elapsed = dict(elapsed or {})
        mark = self._mark()
        try:
            commit = self.scheduler.accept(
                name, result, measured_duration=measured_duration, charge=charge
            )
        except ReturnViolation as violation:
            record = Record(
                REJECTED,
                {
                    "execution": execution,
                    "instance": name,
                    "result": encode_result(
                        result, full=self.full, full_ports=self._full_ports(name)
                    ),
                    "measured_duration": measured_duration,
                    "violation": violation.kind.value,
                    "detail": violation.detail,
                },
            )
            return Offer(None, violation, (record, *self._consequences(mark, {})))
        self.pending_adds.update((added.instance, added) for added in commit.added)
        flight = self.calls.pop(name, None)
        if flight is not None:
            self.batch_ids.pop(base_execution(flight.execution), None)
        document: dict[str, object] = {
            "execution": execution,
            "instance": name,
            "result": encode_result(
                result, full=self.full, full_ports=self._full_ports(name)
            ),
            "result_digest": result_digest(result),
            "measured_duration": measured_duration,
            "elapsed": dict(sorted(elapsed.items())),
            "position": pos(commit.position),
            "tau": pos(commit.tau),
            "deliveries": [list(output.deliveries) for output in commit.outputs],
            "added": [added.instance for added in commit.added],
        }
        document["charge"] = charge or None
        document["round_trip"] = round_trip
        document["task_steps"] = None if task_steps is None else list(task_steps)
        record = Record(COMMIT, document)
        return Offer(commit, None, (record, *self._consequences(mark, elapsed)))

    def violation(
        self, name: str, *, execution: str | None, kind: str, detail: str
    ) -> list[Record]:
        """Count a protocol violation found by the host connection (S5 5.14)."""
        mark = self._mark()
        self.scheduler.count_violation(name)
        record = Record(
            VIOLATION,
            {"instance": name, "execution": execution, "kind": kind, "detail": detail},
        )
        return [record, *self._consequences(mark, {})]

    def initialize_instance(
        self, added: InstanceAdded, timers: Sequence[TimerSet]
    ) -> list[Record]:
        mark = self._mark()
        self.scheduler.initialize_instance(added.instance, timers)
        self.pending_adds.pop(added.instance, None)
        record = Record(
            INSTANCE_INITIALIZED,
            {
                "instance": added.instance,
                "group": added.group,
                "name": added.name,
                "config": added.config,
                "add_time": added.add_time,
                "timers": encode_timers(timers),
            },
        )
        return [record, *self._consequences(mark, {})]

    def step(
        self, elapsed: Mapping[str, int] | None = None
    ) -> tuple[FrameworkEvent | None, list[Record]]:
        """Process at most one framework event (S4 4.7.1)."""
        elapsed = dict(elapsed or {})
        mark = self._mark()
        cuts = len(self.scheduler.journal.cuts)
        if self.scheduler.records_settles:
            removed, released = self.scheduler.decide_settle()
            if removed or released:
                event = FrameworkEvent("settle", None)
                return event, [
                    Record(
                        FRAMEWORK_EVENT,
                        {
                            "kind": "settle",
                            "position": None,
                            "elapsed": dict(sorted(elapsed.items())),
                            "removed": removed,
                            "released": released,
                            "cut": None,
                        },
                    ),
                    *self._consequences(mark, elapsed),
                ]
        event = self.scheduler.step_framework(elapsed)
        consequences = self._consequences(mark, elapsed)
        if event is None and not consequences:
            return None, []
        assert event is not None or elapsed, (
            "a settle must publish progress or decisions"
        )
        document: dict[str, object] = {
            "kind": "settle" if event is None else event.kind,
            "position": None if event is None else pos(event.position),
            "elapsed": dict(sorted(elapsed.items())),
            "removed": [],
            "released": [],
        }
        new_cuts = self.scheduler.journal.cuts[cuts:]
        document["cut"] = new_cuts[0].to_json() if new_cuts else None
        return event, [Record(FRAMEWORK_EVENT, document), *consequences]

    def inject(
        self, target: str, port: str, position: Position, value: object
    ) -> ChangeCheck:
        """Apply a derive injection from `awere` to the state (S4 4.11.3, S10 10.9).

        The derive writes the changed state as the derived run's start (S7
        7.3.5), so the change is not a journal record.
        """
        outcome = self.scheduler.inject(target, port, position, value)
        if outcome.admissible:
            self.scheduler.settle()
        return outcome

    def replace_pending(
        self,
        input_id: str,
        *,
        position: Position | None,
        value: object = None,
        replace_value: bool = False,
    ) -> ChangeCheck:
        """Apply a derive `replace_pending` to the state (S4 4.11.3)."""
        outcome = self.scheduler.replace_pending(
            input_id, position=position, value=value, replace_value=replace_value
        )
        if outcome.admissible:
            self.scheduler.settle()
        return outcome

    def stop(self, *, excluded: Sequence[str] = ()) -> list[Record]:
        """A user stop (S10 10.2): the run ends once no call is in flight.

        `excluded` are open calls of failed components left out of the end
        state (a failure-boundary cut); the fold continues without them.
        """
        self._exclude(excluded)
        mark = self._mark()
        self.scheduler.stop()
        record = Record(STOP, {"kind": "user_stop", "excluded": list(excluded)})
        return [record, *self._consequences(mark, {})]

    def fail(
        self, component: str, outcome: str, *, excluded: Sequence[str] = ()
    ) -> list[Record]:
        """End the run as failed on a failure of `component` (S10 10.4).

        `outcome` is the failure class (S5 5.12), or the end outcome
        `hold_expired` or `hold_abandoned`; the end record names it the same way.
        """
        self._exclude(excluded)
        mark = self._mark()
        self.scheduler.fail(component, outcome)
        record = Record(
            STOP,
            {
                "kind": "failure",
                "component": component,
                "outcome": outcome,
                "excluded": list(excluded),
            },
        )
        return [record, *self._consequences(mark, {})]

    def _exclude(self, excluded: Iterable[str]) -> None:
        """Continue from the state without the open calls `excluded`.

        Rebuilding folds the tracked records again, so the rebuilt journal
        repeats records this fold already has. This fold takes its own records
        first and drops the rebuilt ones. The batches of
        the excluded calls are dropped, wherever the last flush happened to be.
        """
        excluded = frozenset(excluded)
        if not excluded:
            return
        self._flush()
        rebuilt = self.rebuild(excluded)
        rebuilt.scheduler.drain_journal()
        self.scheduler = rebuilt.scheduler
        self.calls = rebuilt.calls
        self.pending_adds = rebuilt.pending_adds
        left_out = self.batches_of(excluded)
        self.left_out |= left_out
        for call in excluded:
            self.batch_ids.pop(base_execution(call), None)
        if self.kept is not None:
            self.kept.batches = [
                b for b in self.kept.batches if b.execution not in left_out
            ]

    def batches_of(self, calls: Iterable[str]) -> frozenset[str]:
        """The execution ids of the batch records of the calls `calls` (wire ids).

        A call this fold did not make has no batch in its journal and is skipped.
        """
        return frozenset(
            self.batch_ids[base_execution(e)]
            for e in calls
            if base_execution(e) in self.batch_ids
        )

    # Replay -------------------------------------------------------------------------

    def apply(self, record: Record, *, excluded: frozenset[str] = frozenset()) -> None:
        """Fold one record (S7 7.8.1).

        `excluded` names calls (by wire execution id) that are left out: the open
        calls of a failure-boundary cut. Their violations are still counted.

        Raises:
            RecordError: the record does not match the state, or a consequence
                the fold produced is missing.
        """
        kind = record_type(record.record_type).kind
        payload = record.payload
        if kind is RecordKind.CONSEQUENCE:
            if not self.expected:
                raise RecordError(f"unexpected consequence record {record.record_type}")
            expected = self.expected.popleft()
            if expected.record_type == record.record_type and canonical_digest(
                dict(expected.payload)
            ) == canonical_digest(dict(payload)):
                return
            raise RecordError(
                f"{record.record_type} differs from the fold's {expected.record_type}"
            )
        if kind is RecordKind.EVIDENCE:
            if self.tracked is not None:
                self.tracked.append(record)
            return  # evidence never changes the state (S7 7.8.1 item 4)
        if kind is RecordKind.CONTROL:
            self._recording_record(record)
            if self.tracked is not None:
                self.tracked.append(record)
            if record.record_type == CHECKPOINT_PUBLISHED:
                self._require_no_expected(record)
                open_calls = frozenset(
                    cast(Sequence[str], payload.get("excluded") or ())
                )
                if open_calls:
                    found = self.rebuild(open_calls | excluded).digest()
                else:
                    found = self.digest()
                if found != payload["state_digest"]:
                    raise RecordError(
                        "the fold differs from the published checkpoint's framework state"
                    )
                if not open_calls and not self.scheduler.in_flight():
                    self.rebase()
            return
        self._require_no_expected(record)
        open_calls = frozenset(cast(Sequence[str], payload.get("excluded") or ()))
        try:
            if record.record_type == STOP and open_calls:
                # The run ends at a failure-boundary cut: without the open calls.
                self._exclude(open_calls | excluded)
            produced = self._apply_causal(record, excluded)
        except (SchedulerError, SchedulerInvariantError, ReturnViolation) as error:
            # A record the scheduler cannot apply, such as an input that safe time
            # excludes (S7 7.8.4 item 6): the journal is refused, not a crash.
            raise RecordError(
                f"{record.record_type} cannot be applied: {error}"
            ) from error
        if self.tracked is not None:
            self.tracked.append(record)
            self.tracked.extend(produced)
        for item in produced:
            if record_type(item.record_type).kind is RecordKind.CONSEQUENCE:
                self.expected.append(item)

    def _require_no_expected(self, record: Record) -> None:
        if self.expected:
            raise RecordError(
                f"{record.record_type} follows before the consequence {self.expected[0].record_type}"
            )

    def _apply_causal(self, record: Record, excluded: frozenset[str]) -> list[Record]:
        p = record.payload
        elapsed = cast(Mapping[str, int], p.get("elapsed") or {})
        match record.record_type:
            case "run.attempt_started":
                if (
                    p.get("state_digest") is not None
                    and self.digest() != p["state_digest"]
                ):
                    raise RecordError("the attempt's start state differs from the fold")
                return []
            case "run.called":
                # An exclusion names a call by its base id or by a retry's id: the
                # call's record holds the base id (S7B 7B.4).
                if base_execution(cast(str, p["execution"])) in {
                    base_execution(e) for e in excluded
                }:
                    return []
                name = cast(str, p["instance"])
                bound = unpos(p["bound"])
                if p["eager"]:
                    assert bound is not None
                    made = self.call(
                        name,
                        cast(str, p["execution"]),
                        eager_bound=bound,
                        elapsed=elapsed,
                    )
                else:
                    measured = (
                        self.scheduler.declaration(name).duration.value == "measured"
                    )
                    made = self.call(
                        name,
                        cast(str, p["execution"]),
                        bound=Bound.DEFAULT if measured else bound,
                        elapsed=elapsed,
                    )
                request = made.request
                if (
                    request.t != p["t"]
                    or pos(request.batch_position) != p["batch"]
                    or pos(request.bound_position) != p["bound"]
                    or [t.id for t in request.timers] != p["timers"]
                    or [i.id for i in request.inputs] != p["inputs"]
                ):
                    raise RecordError(f"call {p['execution']} differs from the fold")
                return list(made.records[1:])
            case "run.committed" | "run.rejected":
                name = cast(str, p["instance"])
                execution = cast(str, p["execution"])
                if record.record_type == REJECTED and base_execution(execution) in {
                    base_execution(e) for e in excluded
                }:
                    self.scheduler.count_violation(name)
                    return []
                flight = self.calls.get(name)
                reissued = self.reissue.get(base_execution(execution))
                if flight is None and reissued is not None:
                    # A call open at the failure-boundary cut this fold started
                    # from, retried in the same attempt: make it now.
                    del self.reissue[base_execution(execution)]
                    self._apply_causal(Record(CALL, reissued), frozenset())
                    flight = self.calls.get(name)
                if flight is None or base_execution(flight.execution) != base_execution(
                    execution
                ):
                    raise RecordError(
                        f"{record.record_type} {execution} has no call in flight"
                    )
                result = decode_result(p["result"])
                full_ports = self._full_ports(name)
                for output in result.outputs:
                    if isinstance(output.value, RecordedDigest) == (
                        self.full or output.port in full_ports
                    ):
                        raise RecordError(
                            f"output on {output.port} differs from recording level"
                        )
                offer = self.offer(
                    name,
                    result,
                    execution=execution,
                    measured_duration=cast(int | None, p.get("measured_duration")),
                    elapsed=elapsed,
                    charge=cast(int | None, p.get("charge")) or 0,
                    round_trip=cast(int | None, p.get("round_trip")),
                    task_steps=cast(tuple[str, ...] | None, p.get("task_steps")),
                )
                if record.record_type == COMMIT:
                    commit = offer.commit
                    if (
                        commit is None
                        or pos(commit.position) != p["position"]
                        or pos(commit.tau) != p["tau"]
                        or [list(o.deliveries) for o in commit.outputs]
                        != p["deliveries"]
                        or [added.instance for added in commit.added] != p["added"]
                        or (
                            self.full
                            and offer.records[0].payload["result_digest"]
                            != p["result_digest"]
                        )
                    ):
                        raise RecordError(f"commit {execution} differs from the fold")
                elif (
                    offer.violation is None
                    or offer.violation.kind.value != p["violation"]
                ):
                    raise RecordError(
                        f"the refusal of {execution} differs from the fold"
                    )
                return list(offer.records[1:])
            case "run.violation":
                return self.violation(
                    cast(str, p["instance"]),
                    execution=cast(str | None, p["execution"]),
                    kind=cast(str, p["kind"]),
                    detail=cast(str, p["detail"]),
                )[1:]
            case "run.instance_initialized":
                added = InstanceAdded(
                    cast(str, p["instance"]),
                    cast(str, p["group"]),
                    cast(str, p["name"]),
                    p["config"],
                    cast(int, p["add_time"]),
                )
                pending = self.pending_adds.get(added.instance)
                if (
                    added != pending
                    or pending is None
                    or canonical_digest(added.config)
                    != canonical_digest(pending.config)
                ):
                    raise RecordError(
                        f"initialization of {added.instance} differs from the fold's add"
                    )
                return self.initialize_instance(added, decode_timers(p["timers"]))[1:]
            case "run.framework_event":
                problem = framework_event_problem(p)
                if problem is not None:
                    pointer, why = problem
                    raise RecordError(f"run.framework_event {pointer or '/'}: {why}")
                if p["kind"] == "settle":
                    mark = self._mark()
                    try:
                        self.scheduler.apply_settle(
                            removed=cast(Sequence[str], p["removed"]),
                            released=cast(Sequence[str], p["released"]),
                        )
                    except SchedulerError as error:
                        raise RecordError(str(error)) from error
                    return self._consequences(mark, elapsed)
                # Replay checks the named framework event without choosing any
                # intervening settle decisions.
                mark = self._mark()
                cuts = len(self.scheduler.journal.cuts)
                event = self.scheduler.step_framework(elapsed)
                consequences = self._consequences(mark, elapsed)
                new_cuts = self.scheduler.journal.cuts[cuts:]
                if (
                    event is None
                    or event.kind != p["kind"]
                    or pos(event.position) != p["position"]
                    or canonical_digest(new_cuts[0].to_json() if new_cuts else None)
                    != canonical_digest(p.get("cut"))
                ):
                    raise RecordError(
                        f"framework event {p['kind']} differs from the fold"
                    )
                return consequences
            case "run.stopped":
                if p["kind"] == "user_stop":
                    return self.stop()[1:]
                return self.fail(cast(str, p["component"]), cast(str, p["outcome"]))[1:]
            case "run.initialized":
                if self.digest() != p["state_digest"]:
                    raise RecordError("the initialized state differs from the fold")
                return []
        raise RecordError(f"{record.record_type} is not a causal record")
