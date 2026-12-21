"""The wire to the scheduler and run control and back (S5 5.7, 5.10).

A value is a portable value with the object_pointers inside it (S5 5.7.2): the wire
`object_pointers` are the scheduler's: the pointers of the references in the value, whose
bytes travel by offer and want (S5 5.10). Snapshot
entries convert between the wire form and run control's.
"""

from __future__ import annotations

from collections.abc import Mapping

from awere.attempt.snapshots import BinaryEntry, Entries, Entry, JsonEntry
from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.errors import ProtocolViolation
from awere.base.protocol.objects import listed_objects
from awere.schedule.model import (
    CallRequest,
    End,
    ObjectReference,
    Objects,
    Output,
    Result,
    TimerSet,
    WakeOn,
    WakeOnReplies,
    WakeOnTimers,
)


def reference(value: ObjectReference) -> wire.ObjectReference:
    return wire.ObjectReference(
        digest=value.digest, media_type=value.media_type, size=value.size
    )


def object_reference(value: wire.ObjectReference) -> ObjectReference:
    return ObjectReference(value.digest, value.size, value.media_type)


def wire_objects(object_pointers: Objects) -> tuple[str, ...]:
    return tuple(object_pointers)


def sched_objects(value: object, object_pointers: tuple[str, ...]) -> Objects:
    """The object_pointers of a received value, checked as the codec does (S5 5.7.2)."""
    try:
        listed_objects(value, object_pointers)
    except ValueError as error:
        raise ProtocolViolation("object_pointers_invalid", str(error)) from None
    return tuple(object_pointers)


def advance_body(request: CallRequest) -> wire.AdvanceBody:
    """The `advance` message of a scheduler call (S5 5.7.2). No microsteps go out."""
    bound: wire.Bound = (
        wire.BoundNone() if request.bound is None else wire.BoundTime(at=request.bound)
    )
    inputs = [
        wire.Input(
            effective=item.effective,
            sender=item.sender,
            id=item.id,
            object_pointers=wire_objects(item.object_pointers),
            port=item.port,
            reply_to=item.reply_to,
            stamp=item.stamp,
            value=item.value,
        )
        for item in request.inputs
    ]
    return wire.AdvanceBody(
        bound=bound,
        execution=request.execution,
        inputs=tuple(inputs),
        t=request.t,
        timers_due=tuple(wire.Timer(at=t.at, id=t.id) for t in request.timers),
    )


def sched_result(body: wire.AdvancedBody) -> Result:
    """The scheduler's `Result` of an `advanced` body."""
    outputs = [
        Output(
            item.port,
            item.value,
            request_id=item.request_id,
            reply_to=item.reply_to,
            object_pointers=sched_objects(item.value, item.object_pointers),
            receiver=item.receiver,
        )
        for item in body.outputs
    ]
    timers = body.timers
    wake: WakeOn | None = None
    if isinstance(body.wake_on, wire.WakeOnReplies):
        wake = WakeOnReplies(frozenset(body.wake_on.ids))
    elif isinstance(body.wake_on, wire.WakeOnTimers):
        wake = WakeOnTimers()
    return Result(
        t_end=body.t_end,
        outputs=tuple(outputs),
        timers=()
        if timers is None
        else tuple(TimerSet(t.id, t.at) for t in timers.set),
        cancel=() if timers is None else tuple(timers.cancel),
        wake_on=wake,
        end=None if body.end is None else End(body.end.outcome, body.end.reason),
    )


def converted(
    wire_entries: Mapping[str, wire.SnapshotEntry], entries: Entries
) -> Converted:
    """Each run-control entry with the wire entry that carries it (see `run_entries`)."""
    return {key: (wire_entries[key], entries[key]) for key in entries}


def wire_snapshot(entries: Entries) -> wire.Snapshot:
    """A stored snapshot as the wire `snapshot` of `restore` (S5 5.7.4)."""
    result: dict[str, wire.SnapshotEntry] = {}
    for key, entry in sorted(entries.items()):
        match entry:
            case JsonEntry(value=value):
                result[key] = wire.SnapshotEntryJson(value=value)
            case BinaryEntry(digest=digest, size=size, media_type=media_type):
                result[key] = wire.SnapshotEntryBinary(
                    object=wire.ObjectReference(
                        digest=digest, media_type=media_type, size=size
                    )
                )
    return wire.Snapshot(entries=result)


type Converted = dict[str, tuple[wire.SnapshotEntry, Entry]]
"""Run-control entries by key, with the wire entries they stand for."""


def run_entries(
    entries: Mapping[str, wire.SnapshotEntry], known: Converted | None = None
) -> Entries:
    """Resolved wire entries (no `unchanged`) as run control's entries.

    An entry that is the very wire entry in `known` (the host's baseline, which an
    `unchanged` entry resolves to) becomes the run-control entry it became before,
    the same object: run control's snapshot memo then recognizes it and neither
    encodes, hashes nor stores it again."""
    result: Entries = {}
    for key, entry in sorted(entries.items()):
        held = None if known is None else known.get(key)
        if held is not None and held[0] is entry:
            result[key] = held[1]
            continue
        match entry:
            case wire.SnapshotEntryJson(value=value):
                result[key] = JsonEntry(value)
            case wire.SnapshotEntryBinary(object=ref):
                result[key] = BinaryEntry(ref.digest, ref.size, ref.media_type)
            case _:
                raise ProtocolViolation(
                    "unchanged_invalid",
                    f"entry {key!r} is unchanged against no baseline",
                )
    return result
