"""Journal record types of framework contract 1.0 (spec S7 7.5, 7.8, 7.13; S4; S10).

Each attempt has one journal stream. A record is one of three kinds:

- **causal**: `apply` re-executes the scheduler operation it records (S7 7.8.2):
  the attempt start, the instances' `initialize` results, a call, a commit, a
  refused result, a protocol violation, a dynamic instance's `initialize`, a framework
  event, a derive change, a stop;
- **consequence**: produced by the causal record just before it (an input not
  delivered, a pending end, a dynamic-instance reply, the end record, the "after run
  end" role). `apply` checks it against what the fold produced;
- **control**: run control and evidence about execution: failures, retries,
  holds, pause and resume, catch-up, checkpoint publication, the attempt end.
  `apply` leaves the framework state unchanged (S7 7.5.1 item 4).

Every type has its own format identifier and version (`RECORD_TYPES`); the
journal's `record_version` column carries the version. The values here are
portable documents (S1); positions are ``[t, m]``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import cast

from awere.base.canonical import canonical_bytes
from awere.base.digest import canonical_digest
from awere.logical_time.position import Position
from awere.schedule.model import (
    End,
    Output,
    RecordedDigest,
    Result,
    TimerSet,
    WakeOn,
    WakeOnReplies,
    WakeOnTimers,
    get_objects,
    get_value,
    put_value,
    value_digest,
)


class RecordKind(StrEnum):
    """How `apply` treats a record."""

    CAUSAL = "causal"
    CONSEQUENCE = "consequence"
    CONTROL = "control"
    EVIDENCE = "evidence"
    """Non-causal and source-attributed; `apply` ignores it (S7 7.5.1 item 3)."""


@dataclass(frozen=True, slots=True)
class RecordType:
    """One 1.0 journal record type: its name, format and handling."""

    name: str
    kind: RecordKind
    durable: bool = False
    """Flushed at once under both durability modes (S7 7.7 item 3)."""
    version: int = 1
    """The version of the payload format, in `record_version`."""
    normative: bool = False
    """S7B 7B.3 and 7B.4 specify its payload: `attempt.payloads` checks it against the
    built-in schema `awere.journal-record` (S7B 7B.1)."""

    @property
    def format(self) -> str:
        """The format identifier of the record's payload."""
        return "awere." + self.name.replace("_", "-")


PREFIX = "run."
"""The prefix of every current journal record type."""

ATTEMPT_STARTED = PREFIX + "attempt_started"
INITIALIZED = PREFIX + "initialized"
CALL = PREFIX + "called"
COMMIT = PREFIX + "committed"
REJECTED = PREFIX + "rejected"
VIOLATION = PREFIX + "violation"
INSTANCE_INITIALIZED = PREFIX + "instance_initialized"
FRAMEWORK_EVENT = PREFIX + "framework_event"
STOP = PREFIX + "stopped"
DROPPED = PREFIX + "dropped"
PENDING_END = PREFIX + "pending_end"
DYNAMIC_INSTANCE = PREFIX + "dynamic_instance"
RUN_ENDED = PREFIX + "ended"
FAILURE = PREFIX + "failed"
RETRY = PREFIX + "retried"
HOLD = PREFIX + "held"
HOLD_EXPIRED = PREFIX + "hold_expired"
PAUSED = PREFIX + "paused"
RESUMED = PREFIX + "resumed"
CATCH_UP = PREFIX + "caught_up"
CHECKPOINT_PUBLISHED = PREFIX + "checkpoint_published"
ATTEMPT_ENDED = PREFIX + "attempt_ended"
HOST_STARTED = PREFIX + "host_started"
EVIDENCE = PREFIX + "evidence"
NETWORK = PREFIX + "network"
RECORDING_SELECTED = PREFIX + "recording_selected"
OUTPUT_DIRECTORIES = PREFIX + "outputs_captured"

RECORD_VERSION = 1
"""The initial version of each journal record format (S7B 7B.1)."""
INITIALIZED_RECORD_VERSION = 1
"""Initialization records use Result timer objects."""
ATTEMPT_STARTED_RECORD_VERSION = 1
"""Attempt-started records with the digest of the upstream trust roots."""
COMMIT_RECORD_VERSION = 1
"""Committed results include nullable charge, task steps and round trip."""
REJECTED_RECORD_VERSION = 1
"""Refused results at either recording level."""
NETWORK_RECORD_VERSION = 1
"""Recording-target settlements identify the entry consumed."""
EVIDENCE_RECORD_VERSION = 1
"""Evidence records list their object_pointers."""
FRAMEWORK_EVENT_RECORD_VERSION = 1
"""Framework events include removals and parked releases."""

_CURRENT = (
    RecordType(
        ATTEMPT_STARTED,
        RecordKind.CAUSAL,
        durable=True,
        version=ATTEMPT_STARTED_RECORD_VERSION,
        normative=True,
    ),
    RecordType(
        INITIALIZED,
        RecordKind.CAUSAL,
        durable=True,
        version=INITIALIZED_RECORD_VERSION,
        normative=True,
    ),
    RecordType(CALL, RecordKind.CAUSAL, normative=True),
    RecordType(
        COMMIT,
        RecordKind.CAUSAL,
        version=COMMIT_RECORD_VERSION,
        normative=True,
    ),
    RecordType(
        REJECTED,
        RecordKind.CAUSAL,
        version=REJECTED_RECORD_VERSION,
        normative=True,
    ),
    RecordType(VIOLATION, RecordKind.CAUSAL, normative=True),
    RecordType(
        INSTANCE_INITIALIZED,
        RecordKind.CAUSAL,
        version=INITIALIZED_RECORD_VERSION,
        normative=True,
    ),
    RecordType(
        FRAMEWORK_EVENT,
        RecordKind.CAUSAL,
        version=FRAMEWORK_EVENT_RECORD_VERSION,
        normative=True,
    ),
    RecordType(STOP, RecordKind.CAUSAL, durable=True, normative=True),
    RecordType(DROPPED, RecordKind.CONSEQUENCE, normative=True),
    RecordType(PENDING_END, RecordKind.CONSEQUENCE, normative=True),
    RecordType(DYNAMIC_INSTANCE, RecordKind.CONSEQUENCE, normative=True),
    RecordType(
        NETWORK,
        RecordKind.EVIDENCE,
        version=NETWORK_RECORD_VERSION,
        normative=True,
    ),
    RecordType(RECORDING_SELECTED, RecordKind.CONTROL, normative=True),
    RecordType(RUN_ENDED, RecordKind.CONSEQUENCE, durable=True, normative=True),
    RecordType(FAILURE, RecordKind.CONTROL, durable=True, normative=True),
    RecordType(RETRY, RecordKind.CONTROL, durable=True, normative=True),
    RecordType(HOLD, RecordKind.CONTROL, durable=True, normative=True),
    RecordType(HOLD_EXPIRED, RecordKind.CONTROL, durable=True),
    RecordType(PAUSED, RecordKind.CONTROL),
    RecordType(RESUMED, RecordKind.CONTROL, normative=True),
    RecordType(CATCH_UP, RecordKind.CONTROL, normative=True),
    RecordType(CHECKPOINT_PUBLISHED, RecordKind.CONTROL, durable=True, normative=True),
    RecordType(ATTEMPT_ENDED, RecordKind.CONTROL, durable=True, normative=True),
    RecordType(HOST_STARTED, RecordKind.CONTROL),
    RecordType(OUTPUT_DIRECTORIES, RecordKind.CONTROL),
    RecordType(
        EVIDENCE, RecordKind.EVIDENCE, version=EVIDENCE_RECORD_VERSION, normative=True
    ),
)


RECORD_TYPES: Mapping[str, RecordType] = {value.name: value for value in _CURRENT}
"""Every 1.0 journal record type, by name."""

DURABLE_RECORD_TYPES = frozenset(
    name for name, value in RECORD_TYPES.items() if value.durable
)


class RecordError(ValueError):
    """A 1.0 record is unknown or malformed, or `apply` refuses it."""


def record_type(name: str) -> RecordType:
    """The declaration of a record type; an unknown type is refused."""
    found = RECORD_TYPES.get(name)
    if found is None:
        raise RecordError(f"{name!r} is not a contract 1.0 record type")
    return found


@dataclass(frozen=True, slots=True)
class Record:
    """One journal record: its type and portable payload."""

    record_type: str
    payload: Mapping[str, object]

    @property
    def kind(self) -> RecordKind:
        return record_type(self.record_type).kind


def written_version(record: Record) -> int:
    """The version declared for this record type."""
    return record_type(record.record_type).version


def framework_event_problem(payload: Mapping[str, object]) -> tuple[str, str] | None:
    """Check the shape and conditional fields of a framework event without I/O."""
    if set(payload) != {"kind", "position", "elapsed", "cut", "removed", "released"}:
        return "", "framework event fields are not exact"
    kind = payload["kind"]
    if (payload["cut"] is not None) != (kind == "checkpoint"):
        return "/cut", "a cut is required exactly for a checkpoint event"
    for field in ("removed", "released"):
        decisions = payload[field]
        if not isinstance(decisions, (list, tuple)) or not all(
            isinstance(item, str) for item in decisions
        ):
            return f"/{field}", "expected a list of ids"
        if kind != "settle" and decisions:
            return f"/{field}", "only a settle has decisions"
    if kind == "settle":
        if payload["position"] is not None:
            return "/position", "a settle has no position"
        if not any(payload[field] for field in ("elapsed", "removed", "released")):
            return "", "a settle publishes progress or decisions"
    return None


NON_CAUSAL = (RecordKind.CONTROL, RecordKind.EVIDENCE)
"""Record kinds that `apply` takes without changing the state."""


# Portable encodings -----------------------------------------------------------


def pos(position: Position | None) -> list[int] | None:
    """A position as ``[t, m]``, or None."""
    return None if position is None else [position.t_ticks, position.microstep]


def unpos(value: object) -> Position | None:
    if value is None:
        return None
    if (
        not isinstance(value, (list, tuple))
        or len(value) != 2
        or not all(type(item) is int for item in value)
    ):
        raise RecordError(f"malformed position {value!r}")
    return Position(int(value[0]), int(value[1]))


def need_pos(value: object) -> Position:
    position = unpos(value)
    if position is None:
        raise RecordError("a position is required")
    return position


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
    if data.get("kind") == "timers":
        return WakeOnTimers()
    if data.get("kind") == "replies":
        return WakeOnReplies(frozenset(cast(list[str], data["ids"])))
    raise RecordError(f"malformed wake_on {value!r}")


def encode_output(output: Output, *, full: bool = True) -> dict[str, object]:
    """One output; under digest recording the value is kept as its digest.

    The pointers of the object_pointers inside the value are always recorded. Their
    references stand in the value, so a record kept as a digest owns no object
    (S7 7.4, 7.6.1)."""
    document: dict[str, object] = {"port": output.port, "receiver": output.receiver}
    value = output.value
    if not full and not isinstance(value, RecordedDigest):
        value = RecordedDigest(value_digest(value))
    put_value(document, value, output.object_pointers)
    if output.request_id is not None:
        document["request_id"] = output.request_id
    if output.reply_to is not None:
        document["reply_to"] = output.reply_to
    return document


def decode_output(value: object) -> Output:
    data = cast(Mapping[str, object], value)
    try:
        message = get_value(data)
    except ValueError as error:
        raise RecordError(str(error)) from error
    return Output(
        port=cast(str, data["port"]),
        value=message,
        request_id=cast(str | None, data.get("request_id")),
        reply_to=cast(str | None, data.get("reply_to")),
        object_pointers=get_objects(data),
        receiver=cast(str | None, data.get("receiver")),
    )


def encode_result(
    result: Result, *, full: bool = True, full_ports: frozenset[str] = frozenset()
) -> dict[str, object]:
    """A result as a portable document; `full_ports` are recorded in full anyway."""
    return {
        "t_end": result.t_end,
        "outputs": [
            encode_output(output, full=full or output.port in full_ports)
            for output in result.outputs
        ],
        "timers": {
            "set": [{"id": timer.id, "at": timer.at} for timer in result.timers],
            "cancel": list(result.cancel),
        },
        "wake_on": encode_wake_on(result.wake_on),
        "end": None
        if result.end is None
        else {"outcome": result.end.outcome, "reason": result.end.reason},
    }


def decode_result(value: object) -> Result:
    data = cast(Mapping[str, object], value)
    end = cast(Mapping[str, object] | None, data.get("end"))
    return Result(
        t_end=cast(int | None, data.get("t_end")),
        outputs=tuple(
            decode_output(o) for o in cast(Sequence[object], data["outputs"])
        ),
        timers=tuple(
            TimerSet(cast(str, t["id"]), cast(int, t["at"]))
            for t in cast(
                Sequence[Mapping[str, object]], cast(Mapping, data["timers"])["set"]
            )
        ),
        cancel=tuple(cast(Sequence[str], cast(Mapping, data["timers"])["cancel"])),
        wake_on=decode_wake_on(data.get("wake_on")),
        end=None
        if end is None
        else End(cast(str, end["outcome"]), cast(str, end.get("reason", ""))),
    )


def result_digest(result: Result) -> str:
    """The recorded identity of a full Result, checked during full replay."""
    return canonical_digest(encode_result(result))


def result_difference(expected: Result, replayed: Result) -> str | None:
    """The first field in which a replayed result differs, or None (S10 10.6)."""
    left, right = encode_result(expected), encode_result(replayed)
    for key in ("outputs", "timers", "wake_on", "end", "t_end"):
        if canonical_bytes(left[key]) != canonical_bytes(right[key]):
            return key
    return None


def encode_timers(timers: Sequence[TimerSet]) -> list[dict[str, object]]:
    return [{"id": timer.id, "at": timer.at} for timer in timers]


def decode_timers(value: object) -> tuple[TimerSet, ...]:
    """Decode only the timer representation selected by the record header."""
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise RecordError("initial timers must be a list")
    timers = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"id", "at"}:
            raise RecordError("initial timers must be {id, at} objects")
        identifier, at = item["id"], item["at"]
        if not isinstance(identifier, str) or type(at) is not int:
            raise RecordError("an initial timer needs a text id and integer at")
        timers.append(TimerSet(identifier, at))
    return tuple(timers)


def base_execution(execution: str) -> str:
    """The execution id without a ``/retry-k`` suffix (S5 5.7.2)."""
    head, separator, tail = execution.rpartition("/retry-")
    if separator and tail.isdigit():
        return head
    return execution


def retry_execution(execution: str, k: int) -> str:
    """The id of the k-th retry of a call: its id followed by ``/retry-k``."""
    return f"{base_execution(execution)}/retry-{k}"
