"""Trajectory and end records of the scheduling engine (S4 4.11, 4.12).

The engine appends records in commit order, which depends on wall time. The
`Trajectory` view sorts them by position, so two runs of one scenario can be
compared whatever the order of their calls.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import cast

from awere.base.canonical import canonical_bytes
from awere.base.digest import sha256_text
from awere.logical_time.position import Position
from awere.schedule.model import Objects, RecordedDigest, put_value, value_digest

TRAJECTORY_FORMAT = "awere.trajectory"
TRAJECTORY_VERSION = 1

DRAINING_CONDITIONS = (
    "end",
    "max_messages",
    "component_max_messages",
    "max_microsteps_per_instant",
    "end_time",
)
"""End conditions that drain to a position, in their order at one position.

The run's result is what precedes the position (S4 4.12.3). Several pending ends
at one position are listed in this order (component ends by name).
"""


def pair(position: Position | None) -> list[int] | None:
    """A position as ``[t, m]``, or None for infinity."""
    return None if position is None else [position.t_ticks, position.microstep]


@dataclass(frozen=True, slots=True)
class InputRecord:
    """An input as it was handed over in a batch (or dropped)."""

    id: str
    sender: str
    receiver: str
    port: str
    origin: Position
    stamp: int
    effective: Position
    value: object
    reply_to: str | None = None
    object_pointers: Objects = ()

    def to_json(self) -> dict[str, object]:
        document: dict[str, object] = {
            "id": self.id,
            "sender": self.sender,
            "port": self.port,
            "origin": pair(self.origin),
            "stamp": self.stamp,
            "effective": pair(self.effective),
        }
        put_value(document, self.value, self.object_pointers)
        document["reply_to"] = self.reply_to
        return document


@dataclass(frozen=True, slots=True)
class BatchRecord:
    """One call with its batch: timers in id order, inputs in batch order."""

    component: str
    position: Position
    execution: str
    timers: tuple[tuple[str, int], ...]
    inputs: tuple[InputRecord, ...]

    def to_json(self) -> dict[str, object]:
        return {
            "component": self.component,
            "position": pair(self.position),
            "timers": [[name, at] for name, at in self.timers],
            "inputs": [item.to_json() for item in self.inputs],
        }


@dataclass(frozen=True, slots=True)
class OutputRecord:
    """One committed output with the ids of the inputs it became."""

    sender: str
    position: Position
    emission: int
    port: str
    value: object
    request_id: str | None
    reply_to: str | None
    deliveries: tuple[str, ...]
    object_pointers: Objects = ()
    receiver: str | None = None

    def key(self) -> tuple[Position, str, int]:
        """The order of S4 4.12.4: position, sender name, emission index."""
        return (self.position, self.sender, self.emission)

    def to_json(self) -> dict[str, object]:
        document: dict[str, object] = {
            "sender": self.sender,
            "position": pair(self.position),
            "emission": self.emission,
            "port": self.port,
        }
        put_value(document, self.value, self.object_pointers)
        document.update(
            request_id=self.request_id,
            reply_to=self.reply_to,
            deliveries=sorted(self.deliveries),
        )
        if self.receiver is not None:
            document["receiver"] = self.receiver
        return document


@dataclass(frozen=True, slots=True)
class DropRecord:
    """An input that was not delivered, with the reason."""

    input_id: str
    receiver: str
    effective: Position
    reason: str

    def to_json(self) -> dict[str, object]:
        return {
            "id": self.input_id,
            "receiver": self.receiver,
            "effective": pair(self.effective),
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ComponentEndRecord:
    """A component's own `end` (S4 4.12.1)."""

    component: str
    position: Position
    outcome: str
    reason: str

    def to_json(self) -> dict[str, object]:
        return {
            "component": self.component,
            "position": pair(self.position),
            "outcome": self.outcome,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class DynamicInstanceRecord:
    """A dynamic-instance request and its outcome (S3 3.8)."""

    requester: str
    position: Position
    emission: int
    kind: str
    group: str | None
    instance: str | None
    outcome: str
    reason: str | None = None

    def to_json(self) -> dict[str, object]:
        return {
            "requester": self.requester,
            "position": pair(self.position),
            "emission": self.emission,
            "kind": self.kind,
            "group": self.group,
            "instance": self.instance,
            "outcome": self.outcome,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ComponentCut:
    """One component in a cut: its τ and its framework state (channel state)."""

    tau: Position
    status: str
    timers: tuple[tuple[str, int, Position, int], ...]
    pending: tuple[tuple[str, Position], ...]
    held: tuple[tuple[str, Position], ...]
    wake_on: str | None
    busy_until: int | None = None

    def to_json(self, *, with_tau: bool = True) -> dict[str, object]:
        result: dict[str, object] = {
            "status": self.status,
            "timers": [
                [name, at, pair(position), floor]
                for name, at, position, floor in self.timers
            ],
            "pending": [[name, pair(position)] for name, position in self.pending],
            "held": [[name, pair(position)] for name, position in self.held],
            "wake_on": self.wake_on,
        }
        if with_tau:
            result["tau"] = pair(self.tau)
            result["busy_until"] = self.busy_until
        return result


@dataclass(frozen=True, slots=True)
class CutRecord:
    """A scheduled checkpoint: a single-time cut at (T, 0) (S4 4.11.1)."""

    time: int
    components: Mapping[str, ComponentCut]

    def to_json(self, *, with_tau: bool = True) -> dict[str, object]:
        return {
            "time": self.time,
            "components": {
                name: self.components[name].to_json(with_tau=with_tau)
                for name in sorted(self.components)
            },
        }


@dataclass(frozen=True, slots=True)
class RunEnd:
    """One reason the run ends at a position (a pending end, S4 4.12.3)."""

    condition: str
    position: Position | None
    component: str | None = None
    outcome: str | None = None
    reason: str | None = None

    def to_json(self) -> dict[str, object]:
        return {
            "condition": self.condition,
            "position": pair(self.position),
            "component": self.component,
            "outcome": self.outcome,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class EndRecord:
    """The end record of S4 4.12.1.

    `ends` lists every end at the final position, the first being the condition
    that ended the run. `ran_past` are the components whose τ is after the end
    position (4.12.3 item 3); `after_end` the outputs after it, as
    (sender, position, emission index).
    """

    ends: tuple[RunEnd, ...]
    final_tau: Mapping[str, Position]
    ran_past: tuple[str, ...]
    after_end: tuple[tuple[str, Position, int], ...]
    held: Mapping[str, tuple[str, ...]]
    unanswered: Mapping[str, tuple[str, ...]]
    pending: Mapping[str, tuple[str, ...]]
    violations: Mapping[str, int]

    @property
    def condition(self) -> str:
        return self.ends[0].condition

    @property
    def cutoff(self) -> Position | None:
        """The end position for ends that drain to a position, else None.

        Pending ends and the logical end time stop the run at a position: the
        run's result is what precedes it (S4 4.12.3). Quiescence, the end of every
        component and a user stop end the run after everything was processed.
        """
        if self.condition in DRAINING_CONDITIONS:
            return self.position
        return None

    @property
    def position(self) -> Position | None:
        return self.ends[0].position

    def to_json(self, *, invariant: bool = False) -> dict[str, object]:
        """The record as JSON; `invariant` keeps only what bounds cannot change.

        Final τ values, components that ran past the end and outputs after it
        depend on the bounds and on wall time (S4 4.12.3 item 3, 4.14).
        """
        result: dict[str, object] = {
            "ends": [end.to_json() for end in self.ends],
            "held": {name: list(ids) for name, ids in sorted(self.held.items())},
            "unanswered": {
                name: list(ids) for name, ids in sorted(self.unanswered.items())
            },
            "violations": dict(sorted(self.violations.items())),
        }
        if invariant and self.cutoff is not None:
            return {"ends": result["ends"]}
        if not invariant:
            result["final_tau"] = {
                name: pair(position)
                for name, position in sorted(self.final_tau.items())
            }
            result["ran_past"] = list(self.ran_past)
            result["after_end"] = [
                [sender, pair(position), emission]
                for sender, position, emission in self.after_end
            ]
            result["pending"] = {
                name: list(ids) for name, ids in sorted(self.pending.items())
            }
        return result


def position_of(pair: list[int] | tuple[int, int] | None) -> Position | None:
    """A position from its `[t, m]` document form (None is infinity)."""
    return None if pair is None else Position(pair[0], pair[1])


def run_end_from_document(document: Mapping[str, object]) -> RunEnd:
    """A pending end or run end from its document."""
    return RunEnd(
        condition=cast(str, document["condition"]),
        position=position_of(cast("list[int] | None", document["position"])),
        component=cast("str | None", document.get("component")),
        outcome=cast("str | None", document.get("outcome")),
        reason=cast("str | None", document.get("reason")),
    )


def end_from_document(document: Mapping[str, object]) -> EndRecord:
    """The end record that `EndRecord.to_json` wrote (an attempt record's `end`)."""

    def names(value: object) -> dict[str, tuple[str, ...]]:
        return {
            name: tuple(ids)
            for name, ids in cast("Mapping[str, list[str]]", value).items()
        }

    def position(pair: object) -> Position:
        found = position_of(cast("list[int] | None", pair))
        assert found is not None
        return found

    return EndRecord(
        ends=tuple(
            run_end_from_document(end)
            for end in cast("list[Mapping[str, object]]", document["ends"])
        ),
        final_tau={
            name: position(pair)
            for name, pair in cast(
                "Mapping[str, object]", document["final_tau"]
            ).items()
        },
        ran_past=tuple(cast("list[str]", document["ran_past"])),
        after_end=tuple(
            (cast(str, sender), position(pair), cast(int, emission))
            for sender, pair, emission in cast(
                "list[list[object]]", document["after_end"]
            )
        ),
        held=names(document["held"]),
        unanswered=names(document["unanswered"]),
        pending=names(document["pending"]),
        violations=dict(cast("Mapping[str, int]", document["violations"])),
    )


@dataclass(slots=True)
class Journal:
    """Records in commit order."""

    batches: list[BatchRecord] = field(default_factory=list)
    outputs: list[OutputRecord] = field(default_factory=list)
    drops: list[DropRecord] = field(default_factory=list)
    ends: list[ComponentEndRecord] = field(default_factory=list)
    dynamic_instances: list[DynamicInstanceRecord] = field(default_factory=list)
    cuts: list[CutRecord] = field(default_factory=list)
    timer_cancels_unknown: list[tuple[str, str]] = field(default_factory=list)
    late_deliveries: list[tuple[tuple[Position, str, int], str]] = field(
        default_factory=list
    )
    """Inputs that an output already handed over (`Scheduler.drain_journal`) became
    later, for a dynamic instance: (output key, input id)."""


def drop_causes(journal: Journal) -> Iterator[tuple[str, str, Position]]:
    """An end or removal accounts for both queued and late-arriving drops."""
    for end in journal.ends:
        yield end.component, "receiver_ended", end.position
    for change in journal.dynamic_instances:
        if change.outcome == "removed" and change.instance is not None:
            yield change.instance, "receiver_removed", change.position


@dataclass(frozen=True, slots=True)
class Trajectory:
    """The journal sorted by position, up to an optional end position."""

    batches: tuple[BatchRecord, ...]
    outputs: tuple[OutputRecord, ...]
    drops: tuple[DropRecord, ...]
    ends: tuple[ComponentEndRecord, ...]
    dynamic_instances: tuple[DynamicInstanceRecord, ...]
    cuts: tuple[CutRecord, ...]
    end: EndRecord | None

    @classmethod
    def of(cls, journal: Journal, end: EndRecord | None) -> Trajectory:
        """Sort `journal`; with a pending-end `end`, keep only what precedes it.

        Batches strictly before the end position and outputs at or before it
        form the run's result (S4 4.12.3 item 3).
        """
        limit = None if end is None else end.cutoff

        def batch_ok(position: Position) -> bool:
            return limit is None or position < limit

        def output_ok(position: Position) -> bool:
            return limit is None or position <= limit

        late = {
            (receiver, reason)
            for receiver, reason, position in drop_causes(journal)
            if not output_ok(position)
        }
        return cls(
            batches=tuple(
                sorted(
                    (b for b in journal.batches if batch_ok(b.position)),
                    key=lambda b: (b.position, b.component),
                )
            ),
            outputs=tuple(
                sorted(
                    (o for o in journal.outputs if output_ok(o.position)),
                    key=OutputRecord.key,
                )
            ),
            drops=tuple(
                sorted(
                    (
                        d
                        for d in journal.drops
                        # Whether an output met a dynamic instance before its activation
                        # depends on commit order: journal only.
                        if output_ok(d.effective)
                        and (d.receiver, d.reason) not in late
                        and d.reason != "before_activation"
                    ),
                    key=lambda d: (d.effective, d.input_id),
                )
            ),
            ends=tuple(
                sorted(
                    (e for e in journal.ends if output_ok(e.position)),
                    key=lambda e: (e.position, e.component),
                )
            ),
            dynamic_instances=tuple(
                sorted(
                    (p for p in journal.dynamic_instances if output_ok(p.position)),
                    key=lambda p: (p.position, p.requester, p.emission),
                )
            ),
            cuts=tuple(journal.cuts),
            end=end,
        )

    def to_json(self) -> dict[str, object]:
        """The inspection view, including batches and cuts (S11 11.4)."""
        return {
            "batches": [batch.to_json() for batch in self.batches],
            "outputs": [output.to_json() for output in self.outputs],
            "drops": [drop.to_json() for drop in self.drops],
            "ends": [end.to_json() for end in self.ends],
            "dynamic_instances": [
                record.to_json() for record in self.dynamic_instances
            ],
            "cuts": [cut.to_json(with_tau=False) for cut in self.cuts],
            "end": None if self.end is None else self.end.to_json(invariant=True),
        }

    def document(self) -> dict[str, object]:
        """The bound-invariant trajectory document (S4 4.19)."""
        return {
            "format": TRAJECTORY_FORMAT,
            "version": TRAJECTORY_VERSION,
            "outputs": [trajectory_output(output) for output in self.outputs],
            "inputs": [
                item for batch in self.batches for item in trajectory_inputs(batch)
            ],
            "drops": [drop.to_json() for drop in self.drops],
            "component_ends": [end.to_json() for end in self.ends],
            "dynamic_instances": [item.to_json() for item in self.dynamic_instances],
            "run_end": None if self.end is None else self.end.to_json(invariant=True),
        }

    def digest(self) -> str:
        """The S1 digest of `document`, computed rather than recorded."""
        return sha256_text(canonical_bytes(self.document()))


def trajectory_output(output: OutputRecord) -> dict[str, object]:
    """An output in the normative trajectory: its value digest, no deliveries."""
    document: dict[str, object] = {
        "sender": output.sender,
        "position": pair(output.position),
        "emission": output.emission,
        "port": output.port,
        "value": output.value.digest
        if isinstance(output.value, RecordedDigest)
        else value_digest(output.value),
        "request_id": output.request_id,
        "reply_to": output.reply_to,
    }
    if output.receiver is not None:
        document["receiver"] = output.receiver
    return document


def trajectory_inputs(batch: BatchRecord) -> list[dict[str, object]]:
    """Inputs actually handed over, retaining the batch's S4 4.7.2 order."""
    return [
        {"id": item.id, "receiver": item.receiver, "effective": pair(item.effective)}
        for item in batch.inputs
    ]
