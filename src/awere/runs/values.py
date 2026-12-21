"""Frozen values of a run for the command line: holds, status, failures, logs, snapshot
entries and the result of a run (S10 10.3)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from awere.attempt.snapshots import BinaryEntry, JsonEntry
from awere.attempt.snapshots import Entry as EngineEntry
from awere.attempt.snapshots import entry_id as engine_entry_id
from awere.attempt.store import cited_object_from, thaw
from awere.base.canonical import JsonValue, canonical_bytes, require_canonical_json
from awere.base.digest import sha256_text
from awere.base.refusal import Notice, Refusal
from awere.logical_time.position import Position
from awere.runs.trajectory import (
    end_from_document,
    position_of,
    run_end_from_document,
)
from awere.schedule.records import EndRecord, RunEnd, Trajectory
from awere.values.storage import ObjectStore

if TYPE_CHECKING:
    from awere.attempt import values
    from awere.launch.interface import Collected
    from awere.localrun import run as local
    from awere.lock.lock import Lock


@dataclass(frozen=True, slots=True)
class Hold:
    """A hold: a failure that stopped the attempt until it is resumed or ended
    (S10 10.4)."""

    kind: str
    """`failure`, `diverged`, `capture` (a component failed while captured) or
    `start` (a host did not start or restore)."""
    resumable: bool
    instance: str | None
    """The instance that failed, if one did."""
    failure: str | None
    """The id of the failure record, if one failed."""
    reason: Refusal
    """Why the attempt holds, with the fix."""
    log: tuple[str, ...] = ()
    """The last lines of the failed host's standard error, credentials redacted: private
    diagnostic data that the failure record stores. Empty when there is none, or when
    the hold was read without the objects of its run."""
    timeout: float | None = None
    """Seconds the hold waits for a resume before the attempt ends as failed
    (`hold_expired`, the `unattended` preset); None when it waits for ever. Only a
    live hold knows it: a hold read back from a record has None, and its reason
    says how long it waited."""


def hold_of(hold: values.Hold | None) -> Hold | None:
    """The value of a controller's hold."""
    if hold is None:
        return None
    return Hold(
        hold.kind,
        hold.resumable,
        hold.instance,
        hold.failure,
        hold.reason,
        hold.log_lines,
        hold.timeout,
    )


def hold_from_document(
    document: Mapping[str, object], objects: ObjectStore | None = None
) -> Hold:
    """The hold that `Hold.document` journaled; with the run's `objects`, also the
    host log it points to."""
    log: tuple[str, ...] = ()
    if objects is not None and document.get("log") is not None:
        stored = require_canonical_json(
            objects.get_document(cited_object_from(document["log"]))
        )
        lines = cast("Mapping[str, list[str]]", stored)["stderr_tail"]
        log = tuple(lines)
    return Hold(
        kind=cast(str, document["kind"]),
        resumable=cast(bool, document["resumable"]),
        instance=cast("str | None", document["instance"]),
        failure=cast("str | None", document["failure"]),
        reason=Refusal.from_document(cast(Mapping[str, JsonValue], document["reason"])),
        log=log,
    )


@dataclass(frozen=True, slots=True)
class Status:
    """The read-only view of a live attempt (S10 10.2)."""

    attempt: str
    state: str
    frontier: Position | None
    """The position up to which the attempt has committed; None before it starts."""
    tau: Mapping[str, Position | None]
    """Each instance's τ; None for infinity."""
    in_flight: tuple[str, ...]
    holds: tuple[Hold, ...]
    pending_ends: tuple[RunEnd, ...]
    violations: Mapping[str, int]
    retried: int
    not_deterministic: tuple[str, ...]
    end: EndRecord | None


def status_of(status: values.Status) -> Status:
    """The value of a controller's status."""
    return Status(
        attempt=status.attempt,
        state=status.state,
        frontier=position_of(status.frontier),
        tau={name: position_of(pair) for name, pair in status.tau.items()},
        in_flight=status.in_flight,
        holds=tuple(hold_from_document(h) for h in status.holds),
        pending_ends=tuple(run_end_from_document(e) for e in status.pending_ends),
        violations=dict(status.violations),
        retried=status.retried,
        not_deterministic=status.not_deterministic,
        end=None if status.end is None else end_from_document(status.end),
    )


@dataclass(frozen=True, slots=True)
class Failure:
    """The failure of a host, as the run recorded it (S5 5.12)."""

    failure_class: str
    """`component_error`, `host_lost`, `launch_failure`, `protocol_violation` or
    `watchdog_timeout`."""
    finder: str
    """`framework`, `host` or `launcher`."""
    message: str
    code: str | None = None
    detail: str | None = None
    call: str | None = None
    """The kind of call that failed, if one did."""
    execution: str | None = None
    """The execution of that call."""
    diagnosis: JsonValue = None
    """The component's own diagnosis, if it gave one."""
    conditions: tuple[Mapping[str, object], ...] = ()
    """The AWERE conditions this call met, read from its network settlements."""


def failure_of(body: Any) -> Failure:
    """The value of a host's failure body (S5 5.12)."""
    return Failure(
        failure_class=body.class_,
        finder=body.finder,
        message=body.message,
        code=body.code,
        detail=body.detail,
        call=None if body.call is None else body.call.kind,
        execution=None if body.call is None else body.call.execution,
        diagnosis=body.component_diagnosis,
    )


@dataclass(frozen=True, slots=True)
class HostLog:
    """The private diagnostic log of one host process, credentials redacted (S5 5.2.1
    item 5). It is not evidence."""

    exit_status: int | None
    stdout: str
    stderr: str


def log_of(collected: Collected) -> HostLog:
    """The value of a collected host log."""
    return HostLog(collected.exit_status, collected.stdout, collected.stderr)


@dataclass(frozen=True, slots=True)
class RunResult:
    """What a run left: its state, trajectory, evidence and logs."""

    state: str
    """`succeeded`, `failed` (a failure, a hold that expired, or a hold that nobody was
    left to resume) or `stopped` (a user stop)."""
    lock: Lock
    notices: tuple[Notice, ...]
    stored: local.LazyTrajectory = field(repr=False, compare=False)
    """The trajectory, replayed when it is first read (`trajectory`)."""
    end: EndRecord | None
    """The end record of the latest attempt, as the attempt recorded it."""
    evidence: tuple[local.EvidenceItem, ...]
    failures: Mapping[str, Failure]
    """The failure of each instance whose host failed."""
    logs: Mapping[str, tuple[HostLog, ...]]
    """The logs of each instance's hosts."""
    hold: Hold | None = None
    """The hold that stopped the run, when it held instead of ending."""
    root: Path | None = None
    """The run directory."""
    code_changed: tuple[Notice, ...] = ()
    """A `bundle_modified` notice for each package whose code changed while the
    attempt ran (S7B 7B.9): recorded, not failed."""

    @property
    def trajectory(self) -> Trajectory:
        """The run's trajectory. The first read replays and verifies the journal
        (S7 7.5.1); a result nobody asks for it costs no replay."""
        return self.stored.get()

    def counts(self) -> tuple[int, int]:
        """The numbers of batches and outputs of the trajectory, without holding it
        in memory unless it was read already."""
        return self.stored.counts()

    def trajectory_json(self) -> str:
        """The trajectory and the end record as canonical JSON text."""
        return canonical_bytes(self.trajectory.to_json()).decode("utf-8")


# Snapshots --------------------------------------------------------------------------


class Entry:
    """One named entry of an instance's snapshot (S5 5.7.4): `json` (a portable
    value) or `binary` (an object with its media type). AWERE stores and returns
    entries without parsing them.

    Entries come from `CheckpointView.snapshot`. Two entries are equal when their
    entry ids are.
    """

    __slots__ = ("_inner", "_read")
    _inner: EngineEntry
    _read: Callable[[], bytes]

    def __init__(self) -> None:
        raise TypeError("an Entry is read from a checkpoint")

    @classmethod
    def _of(cls, inner: EngineEntry, read: Callable[[], bytes]) -> Entry:
        """The entry that holds the engine's `inner`; `read` reads its bytes."""
        entry = object.__new__(cls)
        object.__setattr__(entry, "_inner", inner)
        object.__setattr__(entry, "_read", read)
        return entry

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("an Entry is immutable")

    def __repr__(self) -> str:
        return f"Entry(kind={self.kind!r}, id={self.id!r})"

    @property
    def kind(self) -> str:
        """`json` or `binary`."""
        return "json" if isinstance(self._inner, JsonEntry) else "binary"

    @property
    def id(self) -> str:
        """The entry id (S5 5.7.4)."""
        return engine_entry_id(self._inner)

    @property
    def ref(self) -> Mapping[str, JsonValue] | None:
        """The object reference `{digest, media_type, size}` of a binary entry,
        None for a JSON entry."""
        inner = self._inner
        if not isinstance(inner, BinaryEntry):
            return None
        return {
            "digest": inner.digest,
            "media_type": inner.media_type,
            "size": inner.size,
        }

    @property
    def media_type(self) -> str:
        """The media type: the object's, or `application/json` for a JSON entry."""
        inner = self._inner
        return (
            inner.media_type if isinstance(inner, BinaryEntry) else "application/json"
        )

    @property
    def size(self) -> int:
        """The size in bytes (of the canonical encoding for a JSON entry)."""
        inner = self._inner
        if isinstance(inner, BinaryEntry):
            return inner.size
        return len(canonical_bytes(inner.value))

    @property
    def digest(self) -> str:
        """The digest of the entry's bytes (as `read` returns them)."""
        inner = self._inner
        if isinstance(inner, BinaryEntry):
            return inner.digest
        return sha256_text(canonical_bytes(inner.value))

    def read(self) -> bytes:
        """The entry's bytes: the object of a binary entry, verified, or the
        canonical encoding of a JSON entry."""
        inner = self._inner
        if isinstance(inner, JsonEntry):
            return canonical_bytes(inner.value)
        return self._read()

    def value(self) -> JsonValue:
        """The portable value of a JSON entry.

        Raises:
            ValueError: the entry is binary.
        """
        inner = self._inner
        if not isinstance(inner, JsonEntry):
            raise ValueError("a binary entry holds no JSON value")
        return thaw(inner.value)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Entry):
            return NotImplemented
        return self.id == other.id

    def __hash__(self) -> int:
        return hash(self.id)


@dataclass(frozen=True, slots=True)
class Capture:
    """How one instance was captured in a checkpoint."""

    kind: str
    """`author` (the component wrote a snapshot) or `none`."""
    snapshot_digest: str | None
    """The digest of the stored snapshot document."""
    entries: Mapping[str, str]
    """The entry id of each entry, by key."""
    directories: Mapping[str, str] = field(default_factory=dict)
    """The digest of the `awere.directory-tree` of each snapshot directory, by path."""
