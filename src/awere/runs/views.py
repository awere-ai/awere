"""What a run reads back: attempts, checkpoints, origins, derivations and summaries (S7 7.3)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from awere.attempt.snapshots import load_snapshot
from awere.base.canonical import JsonValue
from awere.base.refusing import refuse
from awere.base.schema import ObjectReference
from awere.base.versions import check_version
from awere.directories.tree import display_nodes, read_hierarchy
from awere.runs.objects import entry_reader, read_object
from awere.runs.support import SourceKind, reading
from awere.runs.values import Capture, Entry, Hold
from awere.schedule.records import EndRecord
from awere.values.common import CitedObjectReference
from awere.values.storage import ObjectStore


@dataclass(frozen=True, slots=True)
class AttemptInfo:
    """One attempt of a run: how it started and how it ended (S7 7.3.3)."""

    id: str
    number: int
    state: str
    """`starting`, `running`, `paused`, `held`, or the end state `succeeded`,
    `failed` or `stopped`; an attempt that crashed stays in the state it had."""
    start: Mapping[str, JsonValue]
    """`{kind: fresh | restored | derived, checkpoint, name, content_digest}`."""
    end: EndRecord | None
    """The attempt's end record (S4 4.12), once it ended."""
    hold: Hold | None
    """The hold, while the attempt is held, or the one it ended in."""
    tags: tuple[str, ...]
    engineering: Mapping[str, JsonValue]
    document: Mapping[str, JsonValue] = field(repr=False, compare=False)
    """The attempt record as stored."""
    framework_version: str | None = None
    """The AWERE version that ran the attempt (S5 5.15)."""
    framework_digest: str | None = None
    """The digest of the `awere` package files that ran the attempt (S5 5.15)."""
    hosts: tuple[Mapping[str, JsonValue], ...] = ()
    """Every host the attempt launched, in order, from its `run.host_started`
    records: `{sequence, instance, implementation}`, where `implementation` is the
    host's claim `{name, version}` (None if it made none; S5 5.15)."""
    containment: Mapping[str, JsonValue] = field(default_factory=dict)
    """The `containment` member of the attempt's `run.attempt_started` record (S9
    9.16.2): per instance its `level` and `backend`."""
    outputs: tuple[Mapping[str, JsonValue], ...] = ()
    """The output directories that the attempt captured when instances ended, from its
    `run.outputs_captured` records: `{sequence, instance, reason, directories,
    refused}`, where `directories` maps a path to `{digest, nodes}` (the number of nodes
    of each kind) and `refused` a path to `{code, message}` (S2 2.3 item 12)."""


@dataclass(frozen=True, slots=True)
class CheckpointInfo:
    """A published checkpoint and where it was published (S7 7.3.5)."""

    name: str
    content_digest: str
    kind: str
    """`scheduled`, `on_demand`, `failure_boundary`, or `derived_start` for the
    checkpoint a derived run starts from (listed first). Its name may repeat the
    name of a checkpoint the run publishes later; a name that matches both is
    refused (`checkpoint_ambiguous`), and the digest, which is unique, opens it."""
    attempt: str
    sequence: int
    """The journal sequence of the attempt at which it was published (0 for a
    checkpoint file, which has no journal, and for a derived start, which this
    run did not publish)."""
    cut: Mapping[str, JsonValue]


@dataclass(frozen=True, slots=True)
class CheckpointRef:
    """A checkpoint named by content digest, with its store-local name."""

    content_digest: str
    name: str


@dataclass(frozen=True, slots=True)
class Origin:
    """The origin record of a derived run (`awere.origin` version 1, S7 7.3.5)."""

    source_checkpoint: str
    """The content digest of the checkpoint the run was derived from."""
    source_run_id: str
    source_lock_digest: str
    cut: Mapping[str, JsonValue]
    """The source checkpoint's cut."""
    change_set: tuple[JsonValue, ...]
    """The changes the derive applied, as recorded."""
    source_export_root: str | None
    """The digest of the run export the source checkpoint was taken from, if any."""
    start_checkpoint: CheckpointRef
    """The derived run's own starting checkpoint (kind `derived_start`)."""
    format: str = "awere.origin"
    version: int = 1
    record: Mapping[str, JsonValue] = field(default_factory=dict, compare=False)
    """The record as stored."""

    @classmethod
    def _of(cls, record: Mapping[str, JsonValue]) -> Origin:
        """The typed origin of a stored origin record.

        Raises:
            ValueError: an unsupported origin format or version.
        """
        check_version(record, "awere.origin", highest=1)
        start = cast(Mapping[str, JsonValue], record["start_checkpoint"])
        archive = record.get("source_export_root")
        return cls(
            source_checkpoint=cast(str, record["source_checkpoint"]),
            source_run_id=cast(str, record["source_run_id"]),
            source_lock_digest=cast(str, record["source_lock_digest"]),
            cut=cast(Mapping[str, JsonValue], record["cut"]),
            change_set=tuple(cast(list[JsonValue], record["change_set"])),
            source_export_root=None if archive is None else str(archive),
            start_checkpoint=CheckpointRef(
                cast(str, start["content_digest"]), cast(str, start["name"])
            ),
            format=cast(str, record["format"]),
            version=cast(int, record["version"]),
            record=record,
        )

    def to_document(self) -> dict[str, JsonValue]:
        """The origin as its record: the members of `awere.origin`."""
        return dict(self.record)


type Locate = Callable[[str, str], Sequence[Path]]


@dataclass(frozen=True, slots=True)
class Derivation:
    """One level of a derived run's origin chain (S7 7.3.5 item 4).

    Level 0 is the run that was opened; the run of level k is the source run of
    level k-1 (`origin.source_run_id`)."""

    origin: Origin
    source: Path | None
    """Where the source run was found: a run directory, a run export or a
    checkpoint file; None when it was not found, which ends the chain."""
    problem: str | None = None
    """Why a copy that is there could not be used: it needs a key (pass `--key`) or is
    damaged (verify or re-import it). None when the source was found, or is not there."""
    source_configs: Mapping[str, JsonValue] | None = None
    """The configuration of each instance in the lock the source checkpoint was taken
    under, when the source was found."""


@dataclass(frozen=True, slots=True)
class CheckpointView:
    """A checkpoint read back: the framework state and the instances' snapshots.

    Valid while the `RunHistory` it came from is open.
    """

    info: CheckpointInfo
    lock_digest: str
    state: Mapping[str, JsonValue]
    """The framework state document (`awere.framework-state`): scheduler state,
    pending inputs and timers (S7B 7B.5)."""
    components: Mapping[str, Capture]
    """For each instance: its capture kind (`author` or `none`), the digest of its
    snapshot manifest and the entry ids of its entries."""
    recording: Mapping[str, JsonValue]
    excluded: tuple[Mapping[str, JsonValue], ...]
    """The calls that were open at a failure-boundary cut."""
    _objects: ObjectStore = field(init=False, repr=False, compare=False)
    _manifests: Mapping[str, CitedObjectReference | None] = field(
        init=False, repr=False, compare=False
    )
    _trees: Mapping[str, Mapping[str, CitedObjectReference]] = field(
        init=False, repr=False, compare=False
    )

    @classmethod
    def _of(
        cls,
        info: CheckpointInfo,
        lock_digest: str,
        state: Mapping[str, JsonValue],
        components: Mapping[str, Capture],
        recording: Mapping[str, JsonValue],
        excluded: tuple[Mapping[str, JsonValue], ...],
        objects: ObjectStore,
        manifests: Mapping[str, CitedObjectReference | None],
        trees: Mapping[str, Mapping[str, CitedObjectReference]],
    ) -> CheckpointView:
        """The view that reads its snapshots from `objects` (the library's
        constructor)."""
        view = cls(info, lock_digest, state, components, recording, excluded)
        object.__setattr__(view, "_objects", objects)
        object.__setattr__(view, "_manifests", manifests)
        object.__setattr__(view, "_trees", trees)
        return view

    def directory(self, instance: str, path: str) -> list[Mapping[str, JsonValue]]:
        """The nodes of a snapshot directory of one instance, as its tree holds them."""
        with reading(f"reading the directory {path} of {instance}"):
            tree = self._trees[instance][path]
            return display_nodes(read_hierarchy(self._objects, tree).nodes())

    def snapshot(self, instance: str) -> Mapping[str, Entry]:
        """The snapshot entries of one instance, by key. A binary entry reads its
        object when asked (`Entry.read`)."""
        capture = self.components.get(instance)
        if capture is None:
            refuse(
                "instance_unknown",
                f"reading the snapshot of {instance}",
                "the checkpoint has no such instance",
                "name one of: " + ", ".join(sorted(self.components)),
            )
        manifest = self._manifests[instance]
        if manifest is None:
            return {}
        with reading(f"reading the snapshot of {instance}"):
            objects = self._objects
            return {
                key: Entry._of(entry, entry_reader(objects, entry))
                for key, entry in load_snapshot(objects, manifest).items()
            }

    def snapshots(self) -> dict[str, Mapping[str, Entry]]:
        """The snapshot entries of every instance that has a snapshot."""
        return {
            name: self.snapshot(name)
            for name, capture in sorted(self.components.items())
            if capture.snapshot_digest is not None
        }

    def object(self, ref: ObjectReference | Mapping[str, JsonValue]) -> bytes:
        """The bytes of one object, verified against its digest and size.

        `ref` is an `ObjectReference` or the ``ref`` mapping of an entry of
        `OutputRecord.objects` (``{"digest", "size", "media_type"}``). A checkpoint
        holds the objects of its snapshot entries and of its pending inputs.

        Raises:
            Refused: `ref` is malformed, or the source does not hold the object
                or holds other bytes under its digest.
        """
        return read_object(self._objects, ref, "reading an object of the checkpoint")


@dataclass(frozen=True, slots=True)
class Summary:
    """What a run, a run export or a checkpoint file holds, without replaying it."""

    kind: SourceKind
    run_id: str
    lock_digest: str
    state: str
    """The latest attempt's state; `checkpoint` for a checkpoint file."""
    end: EndRecord | None
    """The latest attempt's end record, once it ended."""
    holds: tuple[Hold, ...]
    """The holds the attempts recorded: the one an attempt is in, or ended in."""
    attempts: tuple[AttemptInfo, ...]
    checkpoints: tuple[CheckpointInfo, ...]
    tags: tuple[str, ...]
    origin: Origin | None
    """The origin of a derived run (S7 7.3.5)."""
    protect_data: bool
    content_root: str | None = None
    """The content root (digest) of the run export or checkpoint file; None for a
    working store."""
    source_export_root: str | None = None
    """For a checkpoint file taken from a run export: that run export's content root."""
    framework_version: str | None = None
    """The AWERE version that started the run (S5 5.15); None for a checkpoint file."""
    framework_digest: str | None = None
    """The digest of the `awere` package files that started the run (S5 5.15); None for
    a checkpoint file."""
    rerun_of: Mapping[str, JsonValue] | None = None
    """For a rerun, `{run_id, lock_digest}` of the lock it planned again (S7 7.3.2)."""
    completeness: Mapping[str, JsonValue] | None = None
    """A run export's verified completeness classification (S7A 7A.2); None for a
    run directory and a checkpoint file."""
    warnings: tuple[Mapping[str, JsonValue], ...] | None = None
    """A run export's verified structural availability warnings."""
    counts: Mapping[str, JsonValue] | None = None
    """A run export's verified counts of records, streams and objects."""
    notices: tuple[Mapping[str, JsonValue], ...] = ()
    """The run record's notices (S7B 7B.9), as recorded: `bundle_modified` with the
    attempt, the package digest and the changed paths."""

    failed_calls: tuple[Mapping[str, object], ...] = ()
    """Failed calls and their record-derived AWERE conditions, over all attempts."""
