"""Declarations, calls, results and errors of the scheduling engine (spec S4).

Times are integer ticks of the run's timebase and positions are
`awere.logical_time.position.Position` values. `None` stands for an infinite position or
an absent bound. Values carried by inputs and outputs are opaque to the engine,
except on dynamic-instance ports (`awere.dynamic-instances`, S3 3.8). A value is a portable
value with the object_pointers inside it (S5 5.7.2): `object_pointers` are the sorted JSON pointers
of the object references in the value, each an object held in the run's store
(S5 5.10). Portable documents carry them as `"value": v` and, when there are any,
`"object_pointers": [pointer, ...]` (`put_value`, `get_objects`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum

from awere.base.canonical import canonical_bytes
from awere.base.digest import is_digest, sha256_text
from awere.base.pointer import split
from awere.logical_time.position import Position

FRAMEWORK_SENDER = "awere"
"""The reserved sender of injections and dynamic-instance replies (S5 5.7.2)."""
INSTANCE = "$instance"
"""Placeholder for the new dynamic instance in a group's connections."""


class DurationSource(Enum):
    """Who determines how far a call advances (S4 4.4.2)."""

    DECLARED = "declared"
    MEASURED = "measured"


class PortKind(Enum):
    """The kind of an output port, which decides the checks on its outputs."""

    MESSAGE = "message"
    REQUEST = "request"
    REPLY = "reply"
    DYNAMIC_INSTANCE_REQUEST = "dynamic_instance_request"
    DYNAMIC_INSTANCE_REPLY = "dynamic_instance_reply"


@dataclass(frozen=True, slots=True)
class SeededShuffle:
    """`seeded_shuffle(seed)` of S4 4.7.2."""

    seed: int


@dataclass(frozen=True, slots=True)
class Priority:
    """`priority(senders)` of S4 4.7.2; `seed` orders the senders not listed."""

    senders: tuple[str, ...]
    seed: int


type SameInstantOrder = SeededShuffle | Priority


@dataclass(frozen=True, slots=True)
class ComponentDecl:
    """The timing declarations of one instance (S4 4.4, S6 6.3.2).

    `sampled` is the sampling period in ticks, or None for continuous acceptance.
    `ports` gives the kind of each output port that is not a plain message port.
    `max_messages` is the optional per-component message limit (S4 4.12.4) and
    `order` an optional per-receiver `same_instant_order` override.
    """

    name: str
    lookahead: int = 0
    duration: DurationSource = DurationSource.DECLARED
    sampled: int | None = None
    run_ending: bool = False
    ports: Mapping[str, PortKind] = field(default_factory=dict)
    max_messages: int | None = None
    same_instant_order: SameInstantOrder | None = None
    routes: bool = False
    recording_routes: frozenset[str] = field(default_factory=frozenset, kw_only=True)
    """Whether the instance has network routes: the tightest bound, no eager calls and
    calls charged with network time (S4 4.5.3, 4.5.6, 4.13)."""
    concurrency_limit: int | None = None
    """For a measured component, the locked `concurrency_limit` of its duration source:
    it is not called while that many measured calls are in flight (S4 4.8 item 7)."""

    def __post_init__(self) -> None:
        if self.lookahead < 0:
            raise ValueError(f"{self.name}: a lookahead is nonnegative")
        if self.sampled is not None and self.sampled <= 0:
            raise ValueError(f"{self.name}: a sampling period is positive")
        if self.concurrency_limit is not None and (
            self.concurrency_limit < 1 or self.duration is not DurationSource.MEASURED
        ):
            raise ValueError(
                f"{self.name}: a concurrency limit is at least 1, for a measured component"
            )
        if self.name == FRAMEWORK_SENDER:
            raise ValueError(f"{self.name!r} is a reserved name")

    def port_kind(self, port: str) -> PortKind:
        return self.ports.get(port, PortKind.MESSAGE)

    def port_of(self, kind: PortKind) -> str | None:
        """The (first, by name) output port of `kind`, or None."""
        names = sorted(name for name, value in self.ports.items() if value is kind)
        return names[0] if names else None


@dataclass(frozen=True, slots=True)
class Connection:
    """One output port of one instance linked to one input port of another (S3 3.3)."""

    sender: str
    out_port: str
    receiver: str
    in_port: str


@dataclass(frozen=True, slots=True)
class DynamicGroup:
    """A group of dynamic instances (S3 3.8). `instance.name` is ignored.

    `connections` use `INSTANCE` for the new dynamic instance on either side.
    """

    id: str
    instance: ComponentDecl
    connections: tuple[Connection, ...]
    max_instances: int
    managers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Injection:
    """A planned injection (S10 10.9): an input from `awere` at a position."""

    position: Position
    instance: str
    port: str
    value: object


@dataclass(frozen=True, slots=True)
class ObjectReference:
    """An object reference: the wire `ref` of S5 5.10.1, content-addressed."""

    digest: str
    size: int
    media_type: str

    def to_json(self) -> dict[str, object]:
        return {
            "digest": self.digest,
            "media_type": self.media_type,
            "size": self.size,
        }

    @classmethod
    def from_json(cls, value: object) -> ObjectReference:
        if not isinstance(value, Mapping) or set(value) != {
            "digest",
            "media_type",
            "size",
        }:
            raise ValueError(f"malformed object reference {value!r}")
        digest, size, media_type = value["digest"], value["size"], value["media_type"]
        if (
            not isinstance(digest, str)
            or type(size) is not int
            or not isinstance(media_type, str)
        ):
            raise ValueError(f"malformed object reference {value!r}")
        return cls(digest, size, media_type)


type Objects = tuple[str, ...]
"""The JSON pointers of the objects inside a value, sorted by code point without
repeats; the member at each is the object's reference. Empty for most values."""


def object_references(
    value: object, object_pointers: Objects
) -> tuple[ObjectReference, ...]:
    """The references at the pointers `object_pointers` of `value` (S5 5.7.2).

    Raises:
        ValueError: A pointer does not name a well-formed reference.
    """
    refs: list[ObjectReference] = []
    for at in object_pointers:
        member = value
        if at:
            if not at.startswith("/"):
                raise ValueError(f"malformed object pointer {at!r}")
            for token in split(at):
                if isinstance(member, Mapping) and token in member:
                    member = member[token]
                elif (
                    isinstance(member, (list, tuple))
                    and token.isdigit()
                    and (token == "0" or not token.startswith("0"))
                    and int(token) < len(member)
                ):
                    member = member[int(token)]
                else:
                    raise ValueError(f"object pointer {at!r} names no member")
        refs.append(ObjectReference.from_json(member))
    return tuple(refs)


@dataclass(frozen=True, slots=True)
class RecordedDigest:
    """Replay-only message identity, outside the portable value domain."""

    digest: str


VALUE_KEY = "value"
OBJECTS_KEY = "object_pointers"


def put_value(
    document: dict[str, object], value: object, object_pointers: Objects = ()
) -> dict[str, object]:
    """Write a value into a portable document: `value`, and `object_pointers` when there are
    any (an empty list is not written)."""
    if isinstance(value, RecordedDigest):
        document["value_digest"] = value.digest
    else:
        document[VALUE_KEY] = value
    if object_pointers:
        document[OBJECTS_KEY] = list(object_pointers)
    return document


def get_value(document: Mapping[str, object]) -> object:
    """Read a value that `put_value` wrote."""
    if ("value_digest" in document) == (VALUE_KEY in document):
        raise ValueError("expected exactly one of value and value_digest")
    if VALUE_KEY in document:
        return document[VALUE_KEY]
    digest = document["value_digest"]
    if not isinstance(digest, str) or not is_digest(digest):
        raise ValueError("invalid value_digest")
    return RecordedDigest(digest)


def get_objects(document: Mapping[str, object]) -> Objects:
    """Read the object_pointers that `put_value` wrote (none when the member is absent)."""
    items = document.get(OBJECTS_KEY, [])
    if not isinstance(items, (list, tuple)) or not all(
        isinstance(item, str) for item in items
    ):
        raise ValueError(f"malformed object_pointers {items!r}")
    if any(not left < right for left, right in zip(items, items[1:], strict=False)):
        raise ValueError(
            f"object_pointers {list(items)!r} are not sorted without repeats"
        )
    return tuple(items)


@dataclass(frozen=True, slots=True)
class TimerSet:
    """A timer to set: a component-chosen string id and a time in ticks."""

    id: str
    at: int


@dataclass(frozen=True, slots=True)
class ScheduleSpec:
    """Everything the engine needs from a lock for one logical run."""

    instances: tuple[ComponentDecl, ...]
    connections: tuple[Connection, ...] = ()
    dynamic_instances: tuple[DynamicGroup, ...] = ()
    same_instant_order: SameInstantOrder = SeededShuffle(0)
    end_time: int | None = None
    checkpoints: tuple[int, ...] = ()
    injections: tuple[Injection, ...] = ()
    max_messages: int | None = None
    max_microsteps_per_instant: int | None = None
    start_time: int = 0


# Results -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Output:
    """One output of a result (S5 5.7.2 `advanced.outputs`).

    `stamp` is not on the wire; an in-process component may give one, and the
    engine checks that it equals `t_end` (S4 4.5.5 check 2).
    """

    port: str
    value: object = None
    request_id: str | None = None
    reply_to: str | None = None
    stamp: int | None = None
    object_pointers: Objects = ()
    """The object_pointers inside `value` (S5 5.7.2)."""
    receiver: str | None = None
    """The one receiver of a directed output (S3 3.3 item 5), or None for fan-out."""


@dataclass(frozen=True, slots=True)
class WakeOnReplies:
    """`wake_on: replies(ids)`: satisfied by a reply to any one of the ids."""

    ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class WakeOnTimers:
    """`wake_on: timers`: every input is held until the next timer batch."""


type WakeOn = WakeOnReplies | WakeOnTimers


@dataclass(frozen=True, slots=True)
class End:
    """`end{outcome, reason}` (S4 4.12)."""

    outcome: str
    reason: str = ""


@dataclass(frozen=True, slots=True)
class Result:
    """The scheduler-relevant content of an `advanced` result (S4 4.5.4).

    `t_end` is None for a measured component.
    """

    t_end: int | None
    outputs: tuple[Output, ...] = ()
    timers: tuple[TimerSet, ...] = ()
    cancel: tuple[str, ...] = ()
    wake_on: WakeOn | None = None
    end: End | None = None


# Calls ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TimerView:
    """A timer of a batch as the component sees it."""

    id: str
    at: int


@dataclass(frozen=True, slots=True)
class InputView:
    """An input of a batch as the component sees it (S5 5.7.2 `input`)."""

    id: str
    port: str
    stamp: int
    effective: int
    value: object
    sender: str
    reply_to: str | None = None
    object_pointers: Objects = ()


@dataclass(frozen=True, slots=True)
class CallRequest:
    """One `advance` call (S4 4.5.3).

    `t`, `bound`, `timers` and `inputs` are what the component sees. The batch
    and bound positions are framework-side and are not sent (microsteps stay
    internal). `bound` is None for "no bound".
    """

    component: str
    execution: str
    t: int
    bound: int | None
    timers: tuple[TimerView, ...]
    inputs: tuple[InputView, ...]
    batch_position: Position | None
    bound_position: Position | None
    measured: bool = False

    @property
    def eager(self) -> bool:
        return self.batch_position is None


# Errors --------------------------------------------------------------------------


class ViolationKind(Enum):
    """Typed protocol violations found by the return checks (S4 4.5.5, S3 3.4)."""

    T_END_MISSING = "t_end_missing"
    T_END_UNEXPECTED = "t_end_unexpected"
    T_END_BEFORE_BATCH = "t_end_before_batch"
    T_END_BEYOND_BOUND = "t_end_beyond_bound"
    STAMP_NOT_T_END = "stamp_not_t_end"
    OUTPUT_BELOW_LOWER_BOUND = "output_below_lower_bound"
    OUTPUT_AT_BOUND_TIME = "output_at_bound_time"
    TIMER_BEFORE_T_END = "timer_before_t_end"
    EAGER_OUTPUT = "eager_output"
    EAGER_END = "eager_end"
    EAGER_TIMER_BEFORE_NEXT_EVENT = "eager_timer_before_next_event"
    REQUEST_WITHOUT_ID = "request_without_id"
    REQUEST_ID_REUSED = "request_id_reused"
    REPLY_UNKNOWN_REQUEST = "reply_unknown_request"
    REPLY_FIELDS_ON_MESSAGE_PORT = "reply_fields_on_message_port"
    DYNAMIC_INSTANCE_REQUEST_INVALID = "dynamic_instance_request_invalid"
    OUTPUT_ON_FRAMEWORK_PORT = "output_on_framework_port"
    DUPLICATE_TIMER_ID = "duplicate_timer_id"
    OUTPUT_RECEIVER_UNKNOWN = "output_receiver_unknown"
    OUTPUT_RECEIVER_NOT_ALLOWED = "output_receiver_not_allowed"


class ReturnViolation(Exception):
    """A result failed a return check; it was not committed (S4 4.5.5, S10)."""

    def __init__(self, component: str, kind: ViolationKind, detail: str) -> None:
        super().__init__(f"{component}: {kind.value}: {detail}")
        self.component = component
        self.kind = kind
        self.detail = detail


class SchedulerError(Exception):
    """The engine was used against its contract, for example a call out of turn."""


class EarlyInput(SchedulerError):
    """An input takes effect where safe time excludes it (S4 4.6.4, S7 7.8.4 item 6).

    A live run never meets one; replay meets one in a journal that no scheduler that
    respects safe time can write, and refuses that journal.
    """


class SchedulerInvariantError(AssertionError):
    """An internal invariant of S4 failed; this is a bug in the engine."""


def value_digest(value: object) -> str:
    """The S1 digest of the complete original value."""
    return sha256_text(canonical_bytes(value))
