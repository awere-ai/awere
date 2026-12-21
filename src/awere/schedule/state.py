"""The scheduler's framework state and its portable form (S4, S7 framework state).

The engine keeps its state in the mutable records below. `encode_*` and
`decode_*` turn them into portable values (S1: maps, lists, strings, integers,
booleans and null; positions are ``[t, m]``) and back, so that
`Scheduler.state()` and `Scheduler.from_state()` can cut and resume a run;
`encode_state` and `decode_state` do it for the whole document (S7B 7B.5).
Input values are carried as they are (`value`); they must be portable values. The
object_pointers inside a value are listed next to it (`object_pointers`: the pointers of their
references in the value, S5 5.7.2), only when there are any.
"""

from __future__ import annotations

import heapq
from bisect import bisect_left, insort
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import cast

from awere.base.recording_positions import ListPosition, read_position
from awere.base.versions import check_version
from awere.logical_time.position import Position
from awere.schedule.model import (
    CallRequest,
    ComponentDecl,
    DurationSource,
    Injection,
    InputView,
    Objects,
    SchedulerError,
    SchedulerInvariantError,
    ScheduleSpec,
    WakeOn,
    WakeOnReplies,
    WakeOnTimers,
    get_objects,
    get_value,
    put_value,
)
from awere.schedule.records import InputRecord
from awere.schedule.safetime import Pos, earliest

STATE_FORMAT = "awere.framework-state"
STATE_VERSION = 1
"""The version every new state is written in (S7B 7B.5)."""


class Status(Enum):
    """The life of a component in a run."""

    LIVE = "live"
    INITIALIZING = "initializing"
    ENDED = "ended"
    REMOVED = "removed"


@dataclass(slots=True)
class TimerItem:
    """A timer in a component's timer table, with its position and floor."""

    id: str
    at: int
    position: Position
    floor: int


@dataclass(slots=True)
class InputItem:
    """A pending or held input with its origin and effective positions."""

    id: str
    receiver: str
    port: str
    sender: str
    emission: tuple[int, int]
    origin: Position
    stamp: int
    effective: Position
    value: object
    reply_to: str | None = None
    request_id: str | None = None
    object_pointers: Objects = ()

    def record(self) -> InputRecord:
        return InputRecord(
            id=self.id,
            sender=self.sender,
            receiver=self.receiver,
            port=self.port,
            origin=self.origin,
            stamp=self.stamp,
            effective=self.effective,
            value=self.value,
            reply_to=self.reply_to,
            object_pointers=self.object_pointers,
        )

    def view(self) -> InputView:
        return InputView(
            id=self.id,
            port=self.port,
            stamp=self.stamp,
            effective=self.effective.t_ticks,
            value=self.value,
            sender=self.sender,
            reply_to=self.reply_to,
            object_pointers=self.object_pointers,
        )


@dataclass(slots=True)
class Flight:
    """A call in flight."""

    request: CallRequest
    batch: Position | None
    floor: int | None
    bound: Position | None
    start: int
    previous_next: Pos


class PendingInputs:
    """A component's pending (non-held) inputs, indexed by effective position.

    Iteration gives arrival order. Serialization sorts by (effective position, id). Internally
    it is the order of a list to which inputs are appended and
    from which they are removed. The index keeps the (effective position,
    arrival number) of every input sorted, so the earliest input and the inputs
    at a position are found without a scan. The effective position of a pending
    input changes only through `move` and `delay_to`; a removal checks that the
    index still agrees with the input.
    """

    __slots__ = ("_index", "_items", "_numbers", "_count")

    def __init__(self, items: Iterable[InputItem] = ()) -> None:
        self._items: dict[int, InputItem] = {}
        self._numbers: dict[int, int] = {}
        self._index: list[tuple[Position, int]] = []
        self._count = 0
        for item in items:
            self.append(item)

    def __iter__(self) -> Iterator[InputItem]:
        return iter(self._items.values())

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, item: object) -> bool:
        return id(item) in self._numbers

    def append(self, item: InputItem) -> None:
        if id(item) in self._numbers:
            raise SchedulerInvariantError(f"input {item.id} is pending twice")
        number = self._count
        self._count += 1
        self._items[number] = item
        self._numbers[id(item)] = number
        insort(self._index, (item.effective, number))

    def _unindex(self, item: InputItem) -> int:
        number = self._numbers[id(item)]
        key = (item.effective, number)
        at = bisect_left(self._index, key)
        if at == len(self._index) or self._index[at] != key:
            raise SchedulerInvariantError(
                f"input {item.id} moved to {item.effective} outside its index"
            )
        del self._index[at]
        return number

    def _remove(self, item: InputItem) -> None:
        del self._items[self._unindex(item)]
        del self._numbers[id(item)]

    def earliest(self) -> Position | None:
        """The earliest effective position, or None when nothing is pending."""
        return self._index[0][0] if self._index else None

    def earliest_except(self, position: Position) -> Position | None:
        """The earliest effective position other than `position`."""
        if not self._index or self._index[0][0] != position:
            return self.earliest()
        at = bisect_left(self._index, (position, self._count))
        return self._index[at][0] if at < len(self._index) else None

    def at(self, position: Position) -> list[InputItem]:
        """The inputs at `position`, in arrival order."""
        start = bisect_left(self._index, (position, -1))
        end = bisect_left(self._index, (position, self._count))
        return [self._items[number] for _, number in self._index[start:end]]

    def take(self, position: Position) -> list[InputItem]:
        """Remove and return the inputs at `position`, in arrival order."""
        taken = self.at(position)
        for item in taken:
            self._remove(item)
        return taken

    def remove_where(self, predicate: Callable[[InputItem], bool]) -> list[InputItem]:
        """Remove and return the inputs that satisfy `predicate`, in arrival order."""
        removed = [item for item in self._items.values() if predicate(item)]
        for item in removed:
            self._remove(item)
        return removed

    def clear(self) -> None:
        self._items.clear()
        self._numbers.clear()
        self._index.clear()

    def move(self, item: InputItem, position: Position) -> None:
        """Give a pending input a new effective position; its arrival order stays."""
        number = self._unindex(item)
        item.effective = position
        insort(self._index, (position, number))

    def delay_to(self, position: Position) -> None:
        """Move every input before `position` to it."""
        end = bisect_left(self._index, (position, -1))
        for _, number in self._index[:end]:
            self._items[number].effective = position
        moved = [(position, number) for _, number in self._index[:end]]
        del self._index[:end]
        for key in moved:
            insort(self._index, key)


@dataclass(frozen=True, slots=True)
class LastCall:
    """An instance's last committed call: its batch position (None for a call without
    a batch) and whether it was busy (S4 4.5.6 item 6)."""

    batch: Position | None
    busy: bool


NO_CALL = LastCall(None, False)
"""The last call of an instance that has not been called: no busy interval."""


@dataclass(slots=True)
class ComponentState:
    """The framework state of one instance or dynamic instance."""

    decl: ComponentDecl
    status: Status
    tau: Position
    timers: dict[str, TimerItem] = field(default_factory=dict)
    pending: PendingInputs = field(default_factory=PendingInputs)
    held: list[InputItem] = field(default_factory=list)
    wake_on: WakeOn | None = None
    flight: Flight | None = None
    delivered_requests: dict[str, tuple[str, str]] = field(default_factory=dict)
    outstanding: dict[str, Position] = field(default_factory=dict)
    group: str | None = None
    added_at: Position | None = None
    removal_at: Position | None = None
    violations: int = 0
    eager_from: tuple[Position, int] | None = None
    parked: list[InputItem] = field(default_factory=list)
    """Inputs from outputs of a busy call of this dynamic instance that lie after the
    earliest position at which its manager could still remove it. They are delivered
    once no remove can come before them, or dropped as `sender_removed` once a
    remove lies before them (S4 4.6.3 item 3), whatever the order of commits."""
    last_call: LastCall | None = None
    """The last committed call, for busy placement (S7 7.8.4 item 6); None when it is
    not known: an engine continued from a state, which does not record it."""

    @property
    def name(self) -> str:
        return self.decl.name

    @property
    def measured(self) -> bool:
        return self.decl.duration is DurationSource.MEASURED

    @property
    def may_be_busy(self) -> bool:
        """Whether a call can be busy: measured, or charged with network time (S4
        4.5.6 item 6). Only then may an input fall before τ after the call."""
        return self.measured or self.decl.routes

    def floor_of(self, item: InputItem) -> int:
        return item.effective.t_ticks + self.decl.lookahead

    def next_event(self) -> Pos:
        """N_j: the earliest non-held item (S4 4.1)."""
        return earliest(
            *(timer.position for timer in self.timers.values()),
            self.pending.earliest(),
        )


@dataclass(slots=True)
class PendingEnd:
    """A pending end of the run (S4 4.12.3)."""

    position: Position
    condition: str
    component: str | None = None
    outcome: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class FeedOutput:
    """A committed output that a dynamic instance added later may still have to receive."""

    sender: str
    port: str
    position: Position
    emission: int
    value: object
    request_id: str | None
    object_pointers: Objects = ()
    receiver: str | None = None


def holds(wake_on: WakeOn, item: InputItem) -> bool:
    """Whether `wake_on` holds `item` (S4 4.5.2 item 3)."""
    if isinstance(wake_on, WakeOnTimers):
        return True
    return item.reply_to is None or item.reply_to not in wake_on.ids


def wake_text(wake_on: WakeOn | None) -> str | None:
    if wake_on is None:
        return None
    if isinstance(wake_on, WakeOnTimers):
        return "timers"
    return "replies:" + ",".join(sorted(wake_on.ids))


# The portable form ------------------------------------------------------------------


def encode_position(position: Position | None) -> list[int] | None:
    return None if position is None else [position.t_ticks, position.microstep]


def decode_position(value: object) -> Position | None:
    if value is None:
        return None
    if not (isinstance(value, list) and len(value) == 2):
        raise SchedulerError(f"a position is a pair of integers, not {value!r}")
    t, m = value
    if not (isinstance(t, int) and isinstance(m, int)):
        raise SchedulerError(f"a position is a pair of integers, not {value!r}")
    return Position(t, m)


def _position(value: object) -> Position:
    position = decode_position(value)
    if position is None:
        raise SchedulerError("a position is missing")
    return position


def encode_input(item: InputItem) -> dict[str, object]:
    return {
        "id": item.id,
        "receiver": item.receiver,
        "port": item.port,
        "sender": item.sender,
        "emission": list(item.emission),
        "origin": encode_position(item.origin),
        "stamp": item.stamp,
        "effective": encode_position(item.effective),
        **put_value({}, item.value, item.object_pointers),
        "reply_to": item.reply_to,
        "request_id": item.request_id,
    }


def decode_input(value: object) -> InputItem:
    data = cast(Mapping[str, object], value)
    emission = cast(list[int], data["emission"])
    return InputItem(
        id=cast(str, data["id"]),
        receiver=cast(str, data["receiver"]),
        port=cast(str, data["port"]),
        sender=cast(str, data["sender"]),
        emission=(emission[0], emission[1]),
        origin=_position(data["origin"]),
        stamp=cast(int, data["stamp"]),
        effective=_position(data["effective"]),
        value=get_value(data),
        reply_to=cast(str | None, data["reply_to"]),
        request_id=cast(str | None, data["request_id"]),
        object_pointers=get_objects(data),
    )


def encode_wake_on(wake_on: WakeOn | None) -> dict[str, object] | None:
    if wake_on is None:
        return None
    if isinstance(wake_on, WakeOnTimers):
        return {"kind": "timers"}
    return {"kind": "replies", "ids": sorted(wake_on.ids)}


def decode_wake_on(value: object) -> WakeOn | None:
    if value is None:
        return None
    data = cast(Mapping[str, object], value)
    if data["kind"] == "timers":
        return WakeOnTimers()
    return WakeOnReplies(frozenset(cast(list[str], data["ids"])))


def ordered_inputs(items: Iterable[InputItem]) -> list[InputItem]:
    """Canonical input order by effective position and id."""
    return sorted(items, key=lambda item: (item.effective, item.id))


def encode_component(component: ComponentState) -> dict[str, object]:
    """Everything but the declaration, which the spec (or the group) gives."""
    eager = component.eager_from
    return {
        "status": component.status.value,
        "tau": encode_position(component.tau),
        "timers": [
            {
                "id": t.id,
                "at": t.at,
                "position": encode_position(t.position),
                "floor": t.floor,
            }
            for t in sorted(component.timers.values(), key=lambda t: t.id)
        ],
        "pending": [encode_input(i) for i in ordered_inputs(component.pending)],
        "held": [encode_input(i) for i in ordered_inputs(component.held)],
        "wake_on": encode_wake_on(component.wake_on),
        "delivered_requests": {
            key: [requester, request]
            for key, (requester, request) in sorted(
                component.delivered_requests.items()
            )
        },
        "outstanding": {
            key: encode_position(position)
            for key, position in sorted(component.outstanding.items())
        },
        "group": component.group,
        "added_at": encode_position(component.added_at),
        "removal_at": encode_position(component.removal_at),
        "violations": component.violations,
        "eager_from": None if eager is None else [encode_position(eager[0]), eager[1]],
    } | (
        {"parked": [encode_input(i) for i in component.parked]}
        if component.parked
        else {}
    )


def decode_component(decl: ComponentDecl, value: object) -> ComponentState:
    data = cast(Mapping[str, object], value)
    eager = cast(list[object] | None, data["eager_from"])
    timers = {}
    for item in cast(list[Mapping[str, object]], data["timers"]):
        timer = TimerItem(
            id=cast(str, item["id"]),
            at=cast(int, item["at"]),
            position=_position(item["position"]),
            floor=cast(int, item["floor"]),
        )
        timers[timer.id] = timer
    delivered = cast(Mapping[str, list[str]], data["delivered_requests"])
    return ComponentState(
        decl=decl,
        status=Status(cast(str, data["status"])),
        tau=_position(data["tau"]),
        timers=timers,
        pending=PendingInputs(
            decode_input(i) for i in cast(list[object], data["pending"])
        ),
        held=[decode_input(i) for i in cast(list[object], data["held"])],
        wake_on=decode_wake_on(data["wake_on"]),
        delivered_requests={k: (v[0], v[1]) for k, v in delivered.items()},
        outstanding={
            k: _position(v)
            for k, v in cast(Mapping[str, object], data["outstanding"]).items()
        },
        group=cast(str | None, data["group"]),
        added_at=decode_position(data["added_at"]),
        removal_at=decode_position(data["removal_at"]),
        violations=cast(int, data["violations"]),
        eager_from=None
        if eager is None
        else (_position(eager[0]), cast(int, eager[1])),
        parked=[decode_input(i) for i in cast(list[object], data.get("parked", []))],
    )


def encode_flight(flight: Flight) -> dict[str, object]:
    """A call in flight, for comparisons only: `from_state` takes cuts without calls."""
    request = flight.request
    return {
        "execution": request.execution,
        "batch": encode_position(flight.batch),
        "floor": flight.floor,
        "bound": encode_position(flight.bound),
        "start": flight.start,
        "previous_next": encode_position(flight.previous_next),
        "timers": [t.id for t in request.timers],
        "inputs": [i.id for i in request.inputs],
    }


def encode_pending_end(end: PendingEnd) -> dict[str, object]:
    return {
        "position": encode_position(end.position),
        "condition": end.condition,
        "component": end.component,
        "outcome": end.outcome,
        "reason": end.reason,
    }


def decode_pending_end(value: object) -> PendingEnd:
    data = cast(Mapping[str, object], value)
    return PendingEnd(
        position=_position(data["position"]),
        condition=cast(str, data["condition"]),
        component=cast(str | None, data["component"]),
        outcome=cast(str | None, data["outcome"]),
        reason=cast(str | None, data["reason"]),
    )


def encode_feed(output: FeedOutput) -> dict[str, object]:
    document: dict[str, object] = {
        "sender": output.sender,
        "port": output.port,
        "position": encode_position(output.position),
        "emission": output.emission,
        **put_value({}, output.value, output.object_pointers),
        "request_id": output.request_id,
    }
    if output.receiver is not None:
        document["receiver"] = output.receiver
    return document


def decode_feed(value: object) -> FeedOutput:
    data = cast(Mapping[str, object], value)
    return FeedOutput(
        sender=cast(str, data["sender"]),
        port=cast(str, data["port"]),
        position=_position(data["position"]),
        emission=cast(int, data["emission"]),
        value=get_value(data),
        request_id=cast(str | None, data["request_id"]),
        object_pointers=get_objects(data),
        receiver=cast(str | None, data.get("receiver")),
    )


def encode_key(key: tuple[Position, str, int]) -> list[object]:
    return [encode_position(key[0]), key[1], key[2]]


def decode_key(value: object) -> tuple[Position, str, int]:
    data = cast(list[object], value)
    return (_position(data[0]), cast(str, data[1]), cast(int, data[2]))


# The framework-state document ---------------------------------------------------------


@dataclass(slots=True)
class FrameworkState:
    """The framework state of an engine in its parts (S7B 7B.5): what `encode_state`
    writes and `decode_state` reads. `Scheduler.state` and `Scheduler.from_state` are
    the engine's side."""

    components: Mapping[str, ComponentState]
    """Static and retained dynamic instances."""
    dynamic_instances: Sequence[str]
    """Retained dynamic instances in add order."""
    added: Mapping[str, int]
    """The last minted number of each group."""
    checkpoints: Sequence[int]
    injections: Sequence[tuple[int, Injection]]
    """Planned injections not yet made, with their index in the spec."""
    changes: int
    pending_ends: Sequence[PendingEnd]
    limit_counts: Mapping[str, int]
    unsettled: Sequence[tuple[Position, str, int]]
    """Committed output keys above the frontier; `decode_state` gives a heap."""
    feed: Mapping[tuple[str, str], Sequence[FeedOutput]]
    """By sender and port."""
    last_event: Pos
    latest_end: Pos
    recording_positions: Mapping[str, ListPosition]
    """Next position of each ordered list or cached request content."""


def encode_state(state: FrameworkState, *, include_flights: bool) -> dict[str, object]:
    """The portable document of `state`, with optional diagnostic flight data."""
    result: dict[str, object] = {
        "format": STATE_FORMAT,
        "version": STATE_VERSION,
        "components": {
            name: encode_component(c) for name, c in sorted(state.components.items())
        },
        "dynamic_instances": list(state.dynamic_instances),
        "dynamic_instance_counts": dict(sorted(state.added.items())),
        "checkpoints": list(state.checkpoints),
        "injections": [index for index, _ in state.injections],
        "changes": state.changes,
        "pending_ends": [encode_pending_end(e) for e in state.pending_ends],
        "limit_counts": dict(sorted(state.limit_counts.items())),
        "unsettled": [encode_key(k) for k in sorted(state.unsettled)],
        "feed": [
            encode_feed(output)
            for key in sorted(state.feed)
            for output in state.feed[key]
        ],
        "last_event": encode_position(state.last_event),
        "latest_end": encode_position(state.latest_end),
    }
    if include_flights:
        result["flights"] = {
            name: encode_flight(c.flight)
            for name, c in sorted(state.components.items())
            if c.flight is not None
        }
    if state.recording_positions:
        result["recording_positions"] = dict(sorted(state.recording_positions.items()))
    return result


def state_document(value: object) -> Mapping[str, object]:
    """`value` as a framework-state document that an engine can continue from.

    Raises:
        SchedulerError: for another format or version, or a state with calls in flight.
    """
    check_version(value, STATE_FORMAT, SchedulerError, highest=STATE_VERSION)
    data = cast(Mapping[str, object], value)
    if data.get("flights"):
        raise SchedulerError("a state with calls in flight cannot be restored")
    return data


def decode_state(spec: ScheduleSpec, data: Mapping[str, object]) -> FrameworkState:
    """The parts of a `state_document` taken under `spec`.

    Raises:
        SchedulerError: for malformed recording entries.
        KeyError, TypeError, ValueError, AttributeError, IndexError: for another
            malformed document; `Scheduler.from_state` refuses it as malformed.
    """
    recorded = data.get("recording_positions", {})
    if not isinstance(recorded, Mapping) or "recording_consumed" in data:
        raise SchedulerError("recording_positions must be a map")
    positions: dict[str, ListPosition] = {}
    for route, position in recorded.items():
        if not isinstance(route, str):
            raise SchedulerError("invalid recording cursor")
        try:
            positions[route] = read_position(position)
        except ValueError as error:
            raise SchedulerError(str(error)) from error
    encoded = cast(Mapping[str, object], data["components"])
    components: dict[str, ComponentState] = {}
    for decl in spec.instances:
        components[decl.name] = decode_component(decl, encoded[decl.name])
    dynamic_instances = cast(
        list[str],
        data["dynamic_instances"],
    )
    groups = {group.id: group for group in spec.dynamic_instances}
    for instance in dynamic_instances:
        value = cast(Mapping[str, object], encoded[instance])
        group_id = value["group"]
        group = groups[cast(str, group_id)]
        decl = replace(group.instance, name=instance)
        components[instance] = decode_component(decl, value)
    added = dict(cast(Mapping[str, int], data["dynamic_instance_counts"]))
    checkpoints = list(cast(list[int], data["checkpoints"]))
    injections = [
        (index, spec.injections[index]) for index in cast(list[int], data["injections"])
    ]
    changes = cast(int, data["changes"])
    pending_ends = [
        decode_pending_end(e) for e in cast(list[object], data["pending_ends"])
    ]
    limit_counts = dict(cast(Mapping[str, int], data["limit_counts"]))
    unsettled = [decode_key(k) for k in cast(list[object], data["unsettled"])]
    heapq.heapify(unsettled)
    feed: dict[tuple[str, str], list[FeedOutput]] = {}
    for value in cast(list[object], data["feed"]):
        output = decode_feed(value)
        feed.setdefault((output.sender, output.port), []).append(output)
    return FrameworkState(
        components=components,
        dynamic_instances=list(dynamic_instances),
        added=added,
        checkpoints=checkpoints,
        injections=injections,
        changes=changes,
        pending_ends=pending_ends,
        limit_counts=limit_counts,
        unsettled=unsettled,
        feed=feed,
        last_event=decode_position(data["last_event"]),
        latest_end=decode_position(data["latest_end"]),
        recording_positions=positions,
    )
