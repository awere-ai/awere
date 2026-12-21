"""Checkpoints (S7 7.11, S4 4.11).

A checkpoint is the framework state at a cut (`awere.framework-state`, stored as an
object) and exactly one component snapshot per instance: an author snapshot
(an `awere.snapshot` document, `snapshots.py`), or `none` for a component without the
`snapshot` capability. Such a component is recovered only by catch-up inside
its own run (`initialize` and a replay of its journaled calls, S10 10.6);
restore and derive from the checkpoint are refused with the fix "add
snapshot" (S10 10.8). The checkpoint document records the lock
digest, the cut (single-time at (T, 0), or mixed-time with each component's τ
and "busy until"), the recording settings in effect and, for a failure-boundary
cut, the calls that were open and are not part of it. Its content digest is its
portable identity (S7 7.3.5).

The `run.checkpoint_published` record owns the document by role; the
document's own role fields own the framework state and the component snapshots,
which own the objects of their entries.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, cast

from awere.attempt.records import CHECKPOINT_PUBLISHED, COMMIT, Record, RecordError
from awere.attempt.store import (
    CHECKPOINT_MEDIA,
    STATE_MEDIA,
    RunStore,
    cited_object_doc,
    cited_object_from,
)
from awere.base.canonical import JsonValue
from awere.base.refusal import Refusal, RefusalClass
from awere.base.versions import check_version
from awere.storage.closure import reachable_objects
from awere.storage.record_roles import (
    check_capture_coverage,
    document_reader,
    journal_roots,
)
from awere.values.common import CitedObjectReference
from awere.values.errors import ObjectIntegrityError, ObjectNotFoundError
from awere.values.storage import ObjectStore

CHECKPOINT_FORMAT = "awere.checkpoint"
CHECKPOINT_FORMAT_VERSION = 1
"""A checkpoint owns framework-state and component snapshot documents."""
CAPTURE_KINDS = ("author", "none")
"""Checkpoint version 1 records `author` for a component snapshot and `none`
when the instance has no author snapshot (S7 7.11.3)."""


@dataclass(frozen=True, slots=True)
class ComponentCapture:
    """One instance's component snapshot in a checkpoint."""

    capture: str
    snapshot: CitedObjectReference | None = None
    entries: Mapping[str, str] = field(default_factory=dict)
    """Entry ids by key, as the host's baseline after restore."""
    directories: Mapping[str, CitedObjectReference] = field(default_factory=dict)
    """The `awere.directory-tree` of each declared snapshot directory, by path."""
    network: CitedObjectReference | None = None
    """The `awere.replay-list` of the instance's open tasks, if any (S7)."""

    def document(self) -> dict[str, object]:
        return {
            "capture": self.capture,
            "snapshot": None
            if self.snapshot is None
            else cited_object_doc(self.snapshot),
            "entries": dict(sorted(self.entries.items())),
            "directories": {
                path: cited_object_doc(tree)
                for path, tree in sorted(self.directories.items())
            },
            "network": None if self.network is None else cited_object_doc(self.network),
        }

    @classmethod
    def from_document(cls, value: object) -> ComponentCapture:
        data = cast(Mapping[str, object], value)
        snapshot = data.get("snapshot")
        network = data.get("network")
        return cls(
            capture=cast(str, data["capture"]),
            snapshot=None if snapshot is None else cited_object_from(snapshot),
            entries=dict(cast(Mapping[str, str], data.get("entries", {}))),
            directories={
                path: cited_object_from(tree)
                for path, tree in cast(
                    Mapping[str, object], data.get("directories", {})
                ).items()
            },
            network=None if network is None else cited_object_from(network),
        )


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """A published checkpoint document."""

    run_id: str
    attempt_id: str
    name: str
    kind: str
    """`scheduled`, `on_demand`, `failure_boundary` or `derived_start`."""
    lock_digest: str
    cut: Mapping[str, JsonValue]
    framework_state: CitedObjectReference
    state_digest: str
    components: Mapping[str, ComponentCapture]
    recording: Mapping[str, JsonValue]
    excluded: tuple[Mapping[str, JsonValue], ...] = ()
    """The `run.called` payloads of the calls open at a failure-boundary cut."""
    journal: Mapping[str, object] = field(default_factory=dict)
    """`{attempt, sequence}`: the journal position of the cut."""
    packages: Mapping[str, JsonValue] = field(default_factory=dict)
    """What each network package keeps: its directory trees and the requests that may
    repeat at startup (S7 7.11.1)."""

    def document(self) -> dict[str, object]:
        return {
            "format": CHECKPOINT_FORMAT,
            "version": CHECKPOINT_FORMAT_VERSION,
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "name": self.name,
            "kind": self.kind,
            "lock_digest": self.lock_digest,
            "cut": dict(self.cut),
            "framework_state": cited_object_doc(self.framework_state),
            "state_digest": self.state_digest,
            "components": {
                name: capture.document()
                for name, capture in sorted(self.components.items())
            },
            "recording": dict(self.recording),
            "excluded": [dict(item) for item in self.excluded],
            "journal": dict(self.journal),
            "packages": dict(self.packages),
        }

    @classmethod
    def from_document(cls, value: object) -> Checkpoint:
        data = cast(Mapping[str, object], value)
        check_version(value, CHECKPOINT_FORMAT, highest=CHECKPOINT_FORMAT_VERSION)
        check_capture_coverage(data)
        journal = cast(Mapping[str, object], data.get("journal", {}))
        return cls(
            run_id=cast(str, data["run_id"]),
            attempt_id=cast(str, data["attempt_id"]),
            name=cast(str, data["name"]),
            kind=cast(str, data["kind"]),
            lock_digest=cast(str, data["lock_digest"]),
            cut=cast(Mapping[str, JsonValue], data["cut"]),
            framework_state=cited_object_from(data["framework_state"]),
            state_digest=cast(str, data["state_digest"]),
            components={
                name: ComponentCapture.from_document(item)
                for name, item in cast(Mapping[str, object], data["components"]).items()
            },
            recording=cast(Mapping[str, JsonValue], data["recording"]),
            excluded=tuple(cast(Sequence[Mapping[str, JsonValue]], data["excluded"])),
            journal=journal,
            packages=cast(Mapping[str, JsonValue], data.get("packages", {})),
        )


@dataclass(frozen=True, slots=True)
class Published:
    """A stored checkpoint: its document, object and content digest."""

    checkpoint: Checkpoint
    object: CitedObjectReference

    @property
    def content_digest(self) -> str:
        return cast(str, self.object.digest)


def make_checkpoint(
    put_json: Callable[[object, str], CitedObjectReference],
    *,
    run_id: str,
    attempt_id: str,
    name: str,
    kind: str,
    lock_digest: str,
    cut: Mapping[str, object],
    state: Mapping[str, object],
    full: bool,
    components: Mapping[str, ComponentCapture],
    recording: Mapping[str, object],
    excluded: Sequence[Mapping[str, object]] = (),
    journal: Mapping[str, object] | None = None,
    packages: Mapping[str, object] | None = None,
) -> Published:
    """Build the checkpoint and cite its framework state using the supplied writer."""
    from awere.attempt.fold import state_digest

    framework = put_json(checkpoint_state(dict(state)), STATE_MEDIA)
    checkpoint = Checkpoint(
        run_id=run_id,
        attempt_id=attempt_id,
        name=name,
        kind=kind,
        lock_digest=lock_digest,
        cut=cast(Mapping[str, JsonValue], cut),
        framework_state=framework,
        state_digest=state_digest(state, full=full),
        components=components,
        recording=cast(Mapping[str, JsonValue], recording),
        excluded=tuple(cast(Sequence[Mapping[str, JsonValue]], excluded)),
        journal=journal or {},
        packages=cast(Mapping[str, JsonValue], packages or {}),
    )
    cited_object = put_json(checkpoint.document(), CHECKPOINT_MEDIA)
    return Published(checkpoint, cited_object)


def published_record(published: Published) -> Record:
    """The `run.checkpoint_published` record that owns a checkpoint."""
    checkpoint = published.checkpoint
    return Record(
        CHECKPOINT_PUBLISHED,
        {
            "name": checkpoint.name,
            "kind": checkpoint.kind,
            "checkpoint": cited_object_doc(published.object),
            "content_digest": published.content_digest,
            "state_digest": checkpoint.state_digest,
            "cut": dict(checkpoint.cut),
            "excluded": [cast(str, item["execution"]) for item in checkpoint.excluded],
        },
    )


class HistorySource(Protocol):
    """Where the records and documents of a run are read from."""

    @property
    def objects(self) -> ObjectStore | None: ...

    def attempts(self) -> list[tuple[str, dict[str, object]]]: ...

    def iterate(
        self, attempt_id: str, start: int = 1
    ) -> Iterator[tuple[int, Record]]: ...

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue: ...


def read_checkpoint(
    store: HistorySource, cited_object: CitedObjectReference
) -> Published:
    return Published(
        Checkpoint.from_document(store.get_json(cited_object)), cited_object
    )


def checkpoint_state(value: object) -> dict[str, object]:
    """Only a replay fold may carry a digest in place of a queued value."""
    state = cast(dict[str, object], value)

    def exact(items: object) -> None:
        for item in cast(Sequence[Mapping[str, object]], items):
            if "value" not in item or "value_digest" in item:
                raise RecordError("a checkpoint must carry exact message values")

    try:
        exact(state["feed"])
        for component in cast(
            Mapping[str, Mapping[str, object]], state["components"]
        ).values():
            for queue in ("pending", "held", "parked"):
                exact(component.get(queue, ()))
    except (AttributeError, KeyError, TypeError) as error:
        raise RecordError(
            "malformed framework state: its queues cannot be read"
        ) from error
    return state


def read_state(store: HistorySource, checkpoint: Checkpoint) -> dict[str, object]:
    return checkpoint_state(store.get_json(checkpoint.framework_state))


def commits_before_start(source: HistorySource, start: Checkpoint) -> Iterator[Record]:
    """Commits inherited across a restore, up to each selected checkpoint."""
    if start.kind == "derived_start":
        return
    attempts = dict(source.attempts())
    seen: set[str] = set()
    while start.kind != "derived_start":
        owner = start.attempt_id
        if owner in seen or owner not in attempts:
            raise RecordError(f"invalid checkpoint ancestry at attempt {owner}")
        seen.add(owner)
        for _, record in source.iterate(owner):
            if record.record_type == COMMIT:
                yield record
            elif (
                record.record_type == CHECKPOINT_PUBLISHED
                and record.payload["name"] == start.name
            ):
                break
        else:
            raise RecordError(f"checkpoint {start.name} is not in {owner}")
        begin = cast(Mapping[str, object], attempts[owner]["start"])
        if begin.get("checkpoint") is None:
            return
        start = read_checkpoint(
            source, cited_object_from(begin["checkpoint"])
        ).checkpoint


def checkpoint_closure(
    objects: ObjectStore, published: Published
) -> tuple[CitedObjectReference, ...]:
    """The verified closure of a checkpoint, by role (S7 7.2, 7.11.5).

    The `run.checkpoint_published` record owns the document, which owns its
    framework state (and the object values of its pending inputs) and its
    component snapshots; each owned object adds its structural closure.

    Raises:
        ObjectIntegrityError: an object differs from its digest.
        ObjectNotFoundError: an object is missing.
    """
    owned = journal_roots(
        CHECKPOINT_PUBLISHED,
        {"checkpoint": cited_object_doc(published.object)},
        ValueError,
        document_reader(objects),
    )
    roots = (published.object, *(cited_object for _, cited_object in owned))
    return reachable_objects(objects, roots)


def restore_checks(
    store: RunStore,
    published: Published,
    *,
    components: Mapping[str, tuple[str, str]],
    code_matches: Callable[[str, tuple[str, str]], bool],
) -> list[Refusal]:
    """The checks of S7 7.11.5 before an attempt starts from a checkpoint.

    Args:
        components: the (object digest, manifest digest) of each instance in
            the lock of the new attempt.
        code_matches: whether the code available for an instance matches the
            identity and content digest in the lock (S7 7.2.2).
    """
    from awere.attempt.fold import state_digest

    refusals: list[Refusal] = []
    checkpoint = published.checkpoint
    try:
        checkpoint_closure(store.storage.objects, published)
        state = read_state(store, checkpoint)
        if state_digest(state, full=True) != checkpoint.state_digest and (
            state_digest(state, full=False) != checkpoint.state_digest
        ):
            raise ObjectIntegrityError("the framework state differs from its digest")
    except (ObjectIntegrityError, ObjectNotFoundError, ValueError) as error:
        refusals.append(
            Refusal(
                "checkpoint_integrity_invalid",
                f"restore from checkpoint {checkpoint.name}",
                f"an object of the checkpoint's closure does not match its digest: {error}",
                "restore from another checkpoint, or from an intact copy of this one",
                RefusalClass.VALIDITY,
            )
        )
    for name, capture in sorted(checkpoint.components.items()):
        if capture.capture not in CAPTURE_KINDS:
            refusals.append(
                Refusal(
                    "capture_kind_invalid",
                    f"restore of {name}'s {capture.capture} capture",
                    "checkpoint version 1 has no representation for machine-bound "
                    "captures (S7 7.11.4)",
                    "select a checkpoint with author snapshots",
                    RefusalClass.ENGINEERING,
                )
            )
    for name, identity in sorted(components.items()):
        if not code_matches(name, identity):
            refusals.append(
                Refusal(
                    "code_mismatch",
                    f"launch of {name}",
                    "the available code does not match the identity and digest in "
                    "the lock, so the restored run would not be the locked one",
                    "provide the locked component version, or restore with a rebind",
                    RefusalClass.VALIDITY,
                )
            )
    return refusals


def snapshot_checks(published: Published, *, what: str) -> list[Refusal]:
    """Refuse a restore or derive that would need a component without a snapshot.

    A component without `snapshot` can be brought back only by catch-up inside
    its own run because its checkpoint carries no snapshot (S7 7.2.1 rule 2).
    """
    checkpoint = published.checkpoint
    return [
        Refusal(
            "snapshot_unavailable",
            f"{what} of {name} from checkpoint {checkpoint.name}",
            f"{name} has no `snapshot` capability, so the checkpoint holds no state "
            "of it; it can be recovered only by catch-up inside its own run",
            "give the component snapshots (snapshot: true in its manifest, with"
            " capture and restore in its host)",
            RefusalClass.ENGINEERING,
        )
        for name, capture in sorted(checkpoint.components.items())
        if capture.capture == "none"
    ]
