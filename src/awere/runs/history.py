"""Reading a run back: `open_run`, `RunHistory` and `inspect` (S7 7.4, 7.5).

One reader serves a working store, a run export and a checkpoint file. A working
store is opened read-only; a run export is opened and verified completely, then one
of its runs is read through the same journals and documents; a checkpoint file is
verified completely and has its one checkpoint and no journals. The sources are in
`runs.sources`, the values read back in `runs.views`.
"""

from __future__ import annotations

import builtins
import functools
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Concatenate, cast

from awere.attempt.checkpoints import Checkpoint, Published, read_state
from awere.attempt.evidence import EvidenceItem, iter_evidence, read_evidence
from awere.attempt.recordings import RecordingObjects, batches_of, suffix_recording
from awere.attempt.records import (
    ATTEMPT_STARTED,
    CHECKPOINT_PUBLISHED,
    FAILURE,
    HOST_STARTED,
    NETWORK,
    OUTPUT_DIRECTORIES,
    RETRY,
)
from awere.attempt.store import (
    RunStore,
    cited_object_from,
    thaw,
)
from awere.attempt.values import AttemptEngineering
from awere.base.canonical import JsonValue
from awere.base.refusal import RefusalClass, Refused
from awere.base.refusing import refuse
from awere.base.schema import ObjectReference
from awere.directories.tree import Directory, read_hierarchy, read_tree
from awere.directories.tree_tar import TarReport, write_tree_tar
from awere.export_key import export_key
from awere.lock.tags import probe_failure_tags
from awere.runs.network import calls, failed_conditions, record_tags
from awere.runs.objects import copy_object, read_object
from awere.runs.records import Record as JournalRecord
from awere.runs.records import record_of
from awere.runs.sources import (
    CheckpointFileSource,
    CheckpointMaterial,
    ExportSource,
    Observed,
    Source,
    StoreSource,
    open_export_run,
)
from awere.runs.support import (
    SourceKind,
    reading,
    source_kind,
    store_directory,
    version_refusal,
)
from awere.runs.trajectory import TrajectoryRecord, end_from_document
from awere.runs.values import Capture, hold_from_document
from awere.runs.views import (
    AttemptInfo,
    CheckpointInfo,
    CheckpointView,
    Derivation,
    Locate,
    Origin,
    Summary,
)
from awere.schedule.records import EndRecord, Trajectory
from awere.values.common import CitedObjectReference
from awere.values.errors import StorageError
from awere.values.storage import ObjectStore

if TYPE_CHECKING:
    from awere.attempt.preparation import DeriveSource
    from awere.attempt.trajectory_stream import Part as TrajectoryPart
    from awere.lock.lock import Lock


def _guarded[**P, T](
    method: Callable[Concatenate[RunHistory, P], T],
) -> Callable[Concatenate[RunHistory, P], T]:
    """Make a reading method refuse (`Refused`) when the run cannot be read."""

    @functools.wraps(method)
    def wrapper(self: RunHistory, *args: P.args, **kwargs: P.kwargs) -> T:
        with reading(f"reading the {self.kind} {self.path}"):
            return method(self, *args, **kwargs)

    return wrapper


type NetworkPayload = Mapping[str, object]
"""The payload of one `run.network` record."""


class RunHistory:
    """One run read back from a working store, a run export or a checkpoint file.

    Open it with `open_run`; close it (or use it as a context manager) to release
    the store or run export. Everything is read from the journals and documents the
    run left; a working store is opened read-only, so a run in progress can be
    read, and each call reads the run as it is then. `lock()`, `end()` and
    `trajectory()` read and fold the records on every call.

    Raises:
        Refused: (every reading method) a record or document cannot be read, or
            the request names something the run does not have.
    """

    kind: SourceKind
    """`store`, `run export` or `checkpoint-file`. A checkpoint file has its one
    checkpoint, its lock and origin, and no attempts or trajectory."""
    path: Path
    run_id: str
    _source: Source
    _run: dict[str, builtins.object]  # `object` is a method here
    _checkpoints: list[tuple[CheckpointInfo, CitedObjectReference]] | None

    def __init__(self) -> None:
        raise TypeError("a RunHistory is opened with open_run")

    @classmethod
    def _of(cls, source: Source, kind: SourceKind, path: Path) -> RunHistory:
        """The history that reads `source` (the library's constructor)."""
        history = object.__new__(cls)
        history._source = source
        history.kind = kind
        history.path = path
        history.run_id, history._run = source.run()
        history._checkpoints = None
        return history

    def __enter__(self) -> RunHistory:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Release the store or run export."""
        self._source.close()

    @property
    def content_root(self) -> str | None:
        """The content root (digest) of the run export or checkpoint file being read;
        None for a working store."""
        if isinstance(self._source, ExportSource):
            return self._source.evidence.content_root
        if isinstance(self._source, CheckpointFileSource):
            return self._source.mounted.content_root
        return None

    @property
    def observed(self) -> Observed:
        """The run's journals and view files, for an observer that reads them record by
        record while the run may still grow (`runs.observe`): read-only, and open as long
        as this history is."""
        return self._source

    @property
    def tags(self) -> tuple[str, ...]:
        """The run's tags, for example `derived` or `patched` (S7 7.3.3)."""
        return tuple(cast(list[str], self._run.get("tags", [])))

    @property
    def notices(self) -> tuple[Mapping[str, JsonValue], ...]:
        """The run record's notices about the run itself, as recorded: for example
        `bundle_modified`, code that changed while an attempt ran it (S7B 7B.9)."""
        recorded = self._run.get("notices", [])
        return tuple(
            cast(Mapping[str, JsonValue], thaw(item))
            for item in (recorded if isinstance(recorded, list) else [])
        )

    @property
    def origin(self) -> Origin | None:
        """The origin of a derived run: its source checkpoint, run, lock, cut and
        change set (S7 7.3.5); None for a run that was started fresh."""
        origin = cast(Mapping[str, JsonValue] | None, self._run.get("origin"))
        return (
            None
            if origin is None
            else Origin._of(cast(Mapping[str, JsonValue], thaw(origin)))
        )

    @property
    def framework_version(self) -> str | None:
        """The AWERE version that started the run (S5 5.15)."""
        version = self._run.get("framework_version")
        return None if version is None else str(version)

    @property
    def framework_digest(self) -> str | None:
        """The digest of the `awere` package files that started the run (S5 5.15)."""
        digest = self._run.get("framework_digest")
        return None if digest is None else str(digest)

    @property
    def rerun_of(self) -> Mapping[str, JsonValue] | None:
        """For a rerun, `{run_id, lock_digest}` of the lock it planned again (S7 7.3.2);
        None otherwise. The origin stays derive-only: lineage does not follow it."""
        found = self._run.get("rerun_of")
        return None if found is None else cast(Mapping[str, JsonValue], thaw(found))

    @property
    def protect_data(self) -> bool:
        """The data protection of this run or portable source (S7 7.4.4)."""
        if isinstance(self._source, ExportSource):
            return self._source.evidence.protect_data
        return cast(bool, self._run["protect_data"])

    @property
    def export_project_protection(self) -> bool | None:
        """The project setting recorded in a run export."""
        if isinstance(self._source, ExportSource):
            return self._source.evidence.project_protect_data
        return None

    @_guarded
    def lock(self) -> Lock:
        """The lock of the latest attempt."""
        from awere.lock.lock import Lock

        attempts = self._source.attempts()
        reference = attempts[-1][1]["lock"] if attempts else self._run["lock"]
        return Lock.from_document(self._source.get_json(cited_object_from(reference)))

    def _lock_of(self, digest: str) -> Lock | None:
        """The lock with `digest` of an attempt of this run (of a checkpoint file:
        its lock); None if no attempt ran under it."""
        from awere.lock.lock import Lock

        attempts = self._source.attempts()
        for reference in [a["lock"] for _, a in attempts] or [self._run["lock"]]:
            lock = Lock.from_document(
                self._source.get_json(cited_object_from(reference))
            )
            if lock.digest == digest:
                return lock
        return None

    @_guarded
    def object(self, ref: ObjectReference | Mapping[str, JsonValue]) -> bytes:
        """The bytes of one object, verified against its digest and size.

        `ref` is an `ObjectReference` or the ``ref`` mapping of an entry of
        `OutputRecord.objects` (``{"digest", "size", "media_type"}``). It works for
        a working store, a run export (an encrypted one opened with its key) and a
        checkpoint file. The whole object is returned; the media type is not part
        of its identity and is not compared.

        Raises:
            Refused: `ref` is malformed (`object_reference_invalid`), or this run
                does not hold the object, or holds other bytes under its digest
                (`object_unknown`).
        """
        return read_object(
            self._source.objects, ref, f"reading an object of the {self.kind}"
        )

    @_guarded
    def copy_object(
        self,
        ref: ObjectReference | Mapping[str, JsonValue],
        write: Callable[[bytes], builtins.object],
    ) -> None:
        """Stream one object into `write`, verified as `object` verifies it, without
        holding it whole (`awere read object`). A failed verification is refused
        after the last chunk, so the caller discards what it wrote."""
        copy_object(
            self._source.objects, ref, write, f"reading an object of the {self.kind}"
        )

    def attempt_locks(self) -> list[Lock]:
        """The lock of every attempt of the run, in order."""
        from awere.lock.lock import Lock

        source = self._source
        return [
            Lock.from_document(source.get_json(cited_object_from(attempt["lock"])))
            for _, attempt in source.attempts()
        ]

    def checkpoint_material(
        self, info: CheckpointInfo, cited_object: CitedObjectReference
    ) -> CheckpointMaterial:
        """What a checkpoint file of checkpoint `info` of this run export is written
        from, including the export's effective data protection. `cited_object` is the
        checkpoint, as `find_checkpoint` found it."""
        source = self._source
        assert isinstance(source, ExportSource)
        run_id, run_record = source.run()
        attempt = dict(source.attempts())[info.attempt]
        origin = cast("Mapping[str, object] | None", run_record.get("origin"))
        return CheckpointMaterial(
            run_id=run_id,
            objects=source.objects,
            checkpoint=cited_object,
            lock=cited_object_from(attempt["lock"]),
            origin=origin,
            protect_data=self.protect_data,
            export_root=source.evidence.content_root,
            containment_tags=probe_failure_tags(self.tags),
            substitution_checks=cast(
                "Mapping[str, str]", attempt.get("substitution_checks", {})
            ),
        )

    def export_schemas(self) -> dict[str, bytes]:
        """The schema documents of this run export, by `<id>/<major>.<minor>.json`."""
        source = self._source
        assert isinstance(source, ExportSource)
        return dict(source.evidence.schema_documents())

    @_guarded
    def object_size(self, digest: str) -> int | None:
        """The size of the object with content digest `digest` that this run holds,
        or None when it holds none."""
        hexdigest = digest.removeprefix("sha256:")
        source = self._source
        if isinstance(source, StoreSource):
            return source.store.storage.objects.size(digest)
        if isinstance(source, ExportSource):
            for found in source.evidence.objects():
                if found.digest == digest:
                    return found.size
            return None
        members = getattr(source.objects, "members")
        try:
            return members.getinfo("objects/sha256-" + hexdigest).file_size
        except KeyError:
            return None

    @_guarded
    def attempts(self) -> list[AttemptInfo]:
        """Every attempt of the run, in order."""
        return [
            _attempt_info(
                i, doc, self._source.objects, *self._versions(i), self._outputs(i)
            )
            for i, doc in self._source.attempts()
        ]

    def _versions(
        self, attempt_id: str
    ) -> tuple[
        str | None,
        str | None,
        tuple[Mapping[str, JsonValue], ...],
        Mapping[str, JsonValue],
    ]:
        """The AWERE version and framework digest an attempt journaled when it started and
        the hosts it launched (S5 5.15)."""
        framework_version: str | None = None
        framework_digest: str | None = None
        hosts: list[Mapping[str, JsonValue]] = []
        containment: Mapping[str, JsonValue] = {}
        for sequence, record in self._source.iterate(
            attempt_id, only=(ATTEMPT_STARTED, HOST_STARTED)
        ):
            if record.record_type == ATTEMPT_STARTED:
                version = record.payload.get("framework_version")
                framework_version = None if version is None else str(version)
                digest = record.payload.get("framework_digest")
                framework_digest = None if digest is None else str(digest)
                found = thaw(record.payload.get("containment"))
                containment = found if isinstance(found, dict) else {}
            else:
                hosts.append(
                    cast(
                        Mapping[str, JsonValue],
                        {
                            "sequence": sequence,
                            "instance": record.payload["instance"],
                            "implementation": thaw(
                                record.payload.get("implementation")
                            ),
                        },
                    )
                )
        return framework_version, framework_digest, tuple(hosts), containment

    @_guarded
    def records(
        self, attempt: str | AttemptInfo, start: int = 1
    ) -> list[tuple[int, JournalRecord]]:
        """The journal records `(sequence, record)` of an attempt from `start`."""
        attempt_id = self._known_attempt(attempt)
        return [
            (sequence, record_of(record))
            for sequence, record in self._source.read(attempt_id, start)
        ]

    def iter_records(
        self, attempt: str | AttemptInfo, start: int = 1
    ) -> Iterator[tuple[int, JournalRecord]]:
        """The journal records `(sequence, record)` of an attempt from `start`, one
        at a time: `records` without holding the journal in memory.

        The records are read in pages while the iterator is consumed, so a run of
        any length is read in memory that does not grow with it. A run in
        progress is read as it is when each page is read.

        Raises:
            Refused: the run has no such attempt (at once), or a record cannot be
                read (when the iterator reaches it).
        """
        attempt_id = self._known_attempt(attempt)
        return self._streamed(
            f"reading the records of {attempt_id}",
            (
                (sequence, record_of(record))
                for sequence, record in self._source.iterate(attempt_id, start)
            ),
        )

    def _known_attempt(self, attempt: str | AttemptInfo) -> str:
        attempt_id = attempt if isinstance(attempt, str) else attempt.id
        with reading(f"reading the records of {attempt_id}"):
            known = {i for i, _ in self._source.attempts()}
        if attempt_id not in known:
            refuse(
                "attempt_unknown",
                f"reading the records of {attempt_id}",
                "the run has no such attempt",
                "name one of: " + ", ".join(sorted(known)),
            )
        return attempt_id

    @staticmethod
    def _streamed[T](what: str, items: Iterator[T]) -> Iterator[T]:
        """`items`, with the failures of reading turned into `Refused`."""
        while True:
            with reading(what):
                try:
                    item = next(items)
                except StopIteration:
                    return
            yield item

    def iter_trajectory(self, part: TrajectoryPart) -> Iterator[TrajectoryRecord]:
        """One part of the trajectory (`batches`, `outputs`, `drops`, `ends`,
        `dynamic_instances` or `cuts`), record by record, in memory that does not grow
        with the run.

        It yields the records of `trajectory().<part>` in the same order. The
        journals are folded and verified like `trajectory` does when the first
        record is asked for; the records are sorted in chunks that are spilled to
        temporary files (about 250 bytes per batch, in the directory `TMPDIR`
        names) and merged while the iterator is consumed. Each call folds the
        journals once, so read a part you need, not all six.

        Raises:
            Refused: a record does not match the fold (`history_unreadable`), or
                this is a checkpoint file, which has no history.
        """
        from awere.attempt.trajectory_stream import stream_trajectory

        self._require_history()
        records, _ = stream_trajectory(self._source, part)
        return self._streamed(
            f"the {part} of the trajectory of {self.path}",
            cast("Iterator[TrajectoryRecord]", records),
        )

    def iter_trajectory_parts(
        self, parts: Sequence[TrajectoryPart]
    ) -> tuple[
        Iterator[tuple[TrajectoryPart, TrajectoryRecord]],
        Callable[[], EndRecord | None],
    ]:
        """`iter_trajectory` of each of `parts` in turn, and then `end`, from one fold
        of the journals (`awere read trajectory`, which otherwise folded once per part
        and once more for the end). The end is known once the records were read.

        Raises:
            Refused: as `iter_trajectory`.
        """
        from awere.attempt.trajectory_stream import stream_trajectory_parts

        self._require_history()
        records, end = stream_trajectory_parts(self._source, parts)
        streamed = self._streamed(
            f"the trajectory of {self.path}",
            cast("Iterator[tuple[TrajectoryPart, TrajectoryRecord]]", records),
        )
        return streamed, end

    def _require_history(
        self,
        fix: str = "read the trajectory from the run's working store or run export",
    ) -> None:
        if isinstance(self._source, CheckpointFileSource):
            refuse(
                "history_unavailable",
                f"the trajectory of {self.path}",
                "a checkpoint file holds one checkpoint and no history",
                fix,
            )

    @_guarded
    def trajectory(self) -> Trajectory:
        """The run's trajectory: the latest attempt after its start cut, joined
        with the attempts it continues (S7 7.3.3). Every checkpoint and
        consequence is verified while the journals are folded.

        Raises:
            Refused: a record does not match the fold (`history_unreadable`),
                or this is a checkpoint file, which has no history.
        """
        from awere.attempt.history import run_trajectory

        self._require_history()
        return run_trajectory(self._source)

    @_guarded
    def lineage(
        self, *, locate: Locate | None = None, key: str | None = None
    ) -> tuple[Derivation, ...]:
        """The origin chain of a derived run, nearest first: this run's
        derivation, then its source run's, up to a run that was started fresh.

        `locate` says where each level's source may be, by source run id and
        source checkpoint digest (the experiment directory's `runs/` and `sources/`);
        the first candidate that holds that run and that checkpoint is the source. A source that
        is not found ends the chain with `source` None: the chain is partial.
        `key` opens encrypted run exports and checkpoint files. A fresh run has an
        empty lineage.
        """
        chain: list[Derivation] = []
        seen = {self.run_id}
        origin = self.origin
        while origin is not None:
            found, upper, where, problem, configs = False, None, None, None, None
            candidates = (
                ()
                if locate is None
                else locate(origin.source_run_id, origin.source_checkpoint)
            )
            for candidate in candidates:
                found, upper, unusable, root, configs = _verified_source(
                    candidate, origin, key
                )
                if found:
                    _bind_export_root(origin, candidate, root)
                    where = candidate
                    break
                problem = problem or unusable
            chain.append(Derivation(origin, where, None if found else problem, configs))
            if not found or origin.source_run_id in seen:
                break
            seen.add(origin.source_run_id)
            origin = upper
        return tuple(chain)

    @_guarded
    def lineage_trajectory(
        self, *, locate: Locate | None = None, key: str | None = None
    ) -> Trajectory:
        """This run's trajectory after the trajectories of its sources up to the
        checkpoints it was derived from: the run as if it had not been derived.

        The sources are found as `lineage` finds them; a source run's prefix is
        its trajectory up to the source checkpoint's cut (a restore from that
        checkpoint would continue it), joined with its own source's, level by
        level. This run's end ends it.

        Raises:
            Refused: a source run was not found (`source_not_found`) or is only a
                checkpoint file (`history_unavailable`), or a record does not match the fold.
        """
        from awere.attempt.history import joined_trajectory

        self._require_history()
        with ExitStack() as stack:
            prefixes = self._lineage_sources(stack, locate=locate, key=key)
            return joined_trajectory(prefixes, self._source)

    def _lineage_sources(
        self, stack: ExitStack, *, locate: Locate | None, key: str | None
    ) -> list[tuple[Source, Checkpoint]]:
        """Open the lineage's verified sources for the lifetime of `stack`."""
        prefixes: list[tuple[Source, Checkpoint]] = []
        for level, derivation in enumerate(self.lineage(locate=locate, key=key)):
            origin = derivation.origin
            if derivation.problem is not None:
                refuse(
                    "source_unreadable",
                    f"the lineage trajectory of {self.run_id}",
                    f"source run {origin.source_run_id} (level {level + 1} of the "
                    f"lineage) is in the experiment directory but cannot be used: "
                    f"{derivation.problem}",
                    "open it with `--key`, or verify or re-import it "
                    "(`awere import FILE -e DIR`)",
                )
            if derivation.source is None:
                refuse(
                    "source_not_found",
                    f"the lineage trajectory of {self.run_id}",
                    f"source run {origin.source_run_id} (level {level + 1} of the "
                    "lineage) is not in the experiment directory",
                    "import its run export into the experiment: "
                    "`awere import FILE -e DIR`",
                )
            source = stack.enter_context(
                open_run(derivation.source, run_id=origin.source_run_id, key=key)
            )
            source._require_history(
                "import the run's export into the experiment "
                "(`awere import FILE -e DIR`), or derive from a run whose history "
                "the directory holds"
            )
            _, cited_object = source.find_checkpoint(origin.source_checkpoint)
            checkpoint = Checkpoint.from_document(source._source.get_json(cited_object))
            prefixes.insert(0, (source._source, checkpoint))
        return prefixes

    @_guarded
    def trajectory_digest(
        self,
        *,
        lineage: bool = False,
        locate: Locate | None = None,
        key: str | None = None,
    ) -> str:
        """The S1 digest of the S4 4.19 document, replayed in bounded memory.

        With `lineage`, join source prefixes as `lineage_trajectory` does; `locate`
        and `key` have the same meaning. No digest is recorded in the run.
        """
        digest, _ = self.trajectory_digest_and_end(
            lineage=lineage, locate=locate, key=key
        )
        return digest

    @_guarded
    def trajectory_digest_and_end(
        self,
        *,
        lineage: bool = False,
        locate: Locate | None = None,
        key: str | None = None,
    ) -> tuple[str, bool]:
        """`trajectory_digest` and whether the replayed run ended, from the same fold
        (`awere read trajectory --digest`, S11 11.4)."""
        from awere.attempt.trajectory_stream import trajectory_digest

        self._require_history()
        with ExitStack() as stack:
            prefixes = (
                self._lineage_sources(stack, locate=locate, key=key) if lineage else []
            )
            return trajectory_digest(self._source, prefixes=prefixes)

    @_guarded
    def end(self) -> EndRecord | None:
        """The trajectory's end record (None while the run has not ended); this
        folds the journals like `trajectory`, without holding the trajectory."""
        from awere.attempt.trajectory_stream import stream_trajectory

        self._require_history()
        records, end = stream_trajectory(self._source, "cuts")
        for _ in records:
            pass
        return end()

    @_guarded
    def evidence(self) -> tuple[EvidenceItem, ...]:
        """Every evidence record of every attempt, in journal order."""
        return tuple(read_evidence(self._source))

    def iter_evidence(self) -> Iterator[EvidenceItem]:
        """Every evidence record of every attempt, in journal order, one at a time:
        `evidence` without holding them all in memory.

        Raises:
            Refused: a record or document cannot be read (when the iterator
                reaches it).
        """
        return self._streamed(
            f"the evidence of {self.path}", iter_evidence(self._source)
        )

    def iter_network(self) -> Iterator[tuple[str, NetworkPayload]]:
        """Every `run.network` record of every attempt, in journal order, with its
        attempt (S9 9.10.3).

        Raises:
            Refused: a record cannot be read (when the iterator reaches it).
        """

        def records() -> Iterator[tuple[str, NetworkPayload]]:
            for attempt_id, _ in self._source.attempts():
                for _, record in self._source.iterate(attempt_id, only={NETWORK}):
                    yield attempt_id, record.payload

        return self._streamed(f"the network records of {self.path}", records())

    @_guarded
    def failed_calls(self) -> tuple[Mapping[str, builtins.object], ...]:
        """Every failed call and the AWERE conditions its execution met."""
        found: list[Mapping[str, builtins.object]] = []
        for attempt, _ in self._source.attempts():
            failures = []
            for _, record in self._source.iterate(attempt, only={FAILURE}):
                failure = record.payload
                position = cast(
                    Mapping[str, builtins.object], failure.get("position", {})
                )
                execution = position.get("failed_execution")
                if execution is not None:
                    failures.append((failure, str(failure["instance"]), str(execution)))
            if not failures:
                continue
            settlements = failed_conditions(
                (r.payload for _, r in self._source.iterate(attempt, only={NETWORK})),
                {(source, execution) for _, source, execution in failures},
            )
            for failure, source, execution in failures:
                found.append(
                    {
                        "attempt": attempt,
                        "instance": source,
                        "execution": execution,
                        "class": failure["class"],
                        **(
                            {"code": failure["code"]}
                            if failure.get("code") is not None
                            else {}
                        ),
                        "message": failure["message"],
                        "conditions": list(settlements.get((source, execution), ())),
                    }
                )
        return tuple(found)

    @_guarded
    def network_tags(self) -> list[dict[str, builtins.object]]:
        """The tags that the run's `run.network` records give, over every attempt
        (S9 9.16.3): the calls of each attempt, whether the run is derived or a
        rerun, the uncertain calls a restore or derive counted in its attempt, and
        the failed executions that were retried; the package requests a restore lost
        or found unconsumed, and the packages that exited (S9 9.6.9); the equal
        overlapping requests with different replies a restore's lists held (S7
        7.12.5)."""
        found: list[dict[str, builtins.object]] = []
        retried: set[builtins.object] = set()
        exempt = 0
        restored: list[dict[str, builtins.object]] = []
        for attempt_id, attempt in self._source.attempts():
            effects = attempt.get("effects")
            if isinstance(effects, Mapping):
                exempt += cast(int, effects.get("uncertain_calls_unacknowledged", 0))
                for tag in (
                    "package_requests_lost",
                    "package_requests_unconsumed",
                    "restore_duplicates_overlapped",
                ):
                    count = effects.get(tag, 0)
                    if count:
                        restored.append({"tag": tag, "count": count})
            payloads = []
            for _, record in self._source.iterate(attempt_id, only={NETWORK, RETRY}):
                if record.record_type == RETRY:
                    retried.add(record.payload.get("failed"))
                else:
                    payloads.append(record.payload)
            found += calls(payloads)
        routes = cast(
            Mapping[str, Mapping[str, object]], self.lock().network.get("routes", {})
        )
        lost = sorted(
            {
                str(cast(Mapping[str, object], target)["package"])
                for call in found
                if call.get("code") == "package_lost"
                and isinstance(
                    target := routes.get(str(call.get("route")), {}).get("target"),
                    Mapping,
                )
            }
        )
        return [
            *record_tags(
                found,
                repeated=self._run.get("origin") is not None
                or self._run.get("rerun_of") is not None,
                exempt=exempt,
                retried=retried,
            ),
            *restored,
            *(
                cast(
                    dict[str, builtins.object], {"tag": "package_lost", "package": key}
                )
                for key in lost
            ),
        ]

    def _outputs(self, attempt_id: str) -> tuple[Mapping[str, JsonValue], ...]:
        """The output directories an attempt captured, with the kinds of nodes of each."""
        found: list[Mapping[str, JsonValue]] = []
        for sequence, record in self._source.iterate(
            attempt_id, only=(OUTPUT_DIRECTORIES,)
        ):
            payload = cast(Mapping[str, JsonValue], thaw(record.payload))
            directories = cast(Mapping[str, JsonValue], payload["directories"])
            found.append(
                {
                    "sequence": sequence,
                    "instance": payload["instance"],
                    "reason": payload["reason"],
                    "directories": {
                        path: self._tree_summary(cited_object_from(tree))
                        for path, tree in sorted(directories.items())
                    },
                    "refused": payload["refused"],
                }
            )
        return tuple(found)

    def _tree_summary(self, reference: CitedObjectReference) -> JsonValue:
        counts: dict[str, JsonValue] = {}
        for node in self._tree_hierarchy(reference).nodes():
            kind = cast(str, node["kind"])
            counts[kind] = cast(int, counts.get(kind, 0)) + 1
        counts["directory"] = max(0, cast(int, counts.get("directory", 0)) - 1)
        return {"digest": str(reference.digest), "nodes": counts}

    def _tree_hierarchy(self, reference: CitedObjectReference) -> Directory:
        with reading("reading an output directory"):
            return read_hierarchy(self._source.objects, reference)

    @_guarded
    def output_directory(
        self, instance: str, path: str
    ) -> tuple[CitedObjectReference, list[Mapping[str, JsonValue]]]:
        """The latest captured tree of an output directory and its flat nodes.

        Raises:
            Refused: the run has no such output directory (`output_directory_unknown`),
                or its capture was refused (`output_directory_refused`).
        """
        reference = self._output_directory_reference(instance, path)
        with reading("reading an output directory"):
            return reference, read_tree(self._source.objects, reference)

    def _output_directory_reference(
        self, instance: str, path: str
    ) -> CitedObjectReference:
        refused: Mapping[str, JsonValue] | None = None
        for attempt_id, _ in reversed(self._source.attempts()):
            for _, record in reversed(
                list(self._source.iterate(attempt_id, only=(OUTPUT_DIRECTORIES,)))
            ):
                payload = cast(Mapping[str, JsonValue], thaw(record.payload))
                if payload["instance"] != instance:
                    continue
                trees = cast(Mapping[str, JsonValue], payload["directories"])
                if path in trees:
                    reference = cited_object_from(trees[path])
                    return reference
                bad = cast(Mapping[str, Mapping[str, JsonValue]], payload["refused"])
                if path in bad and refused is None:
                    refused = bad[path]
        if refused is not None:
            refuse(
                "output_directory_refused",
                f"exporting the output directory {path} of {instance}",
                f"its capture was refused ({refused['code']}): {refused['message']}",
                "the run holds no tree of it",
            )
        refuse(
            "output_directory_unknown",
            f"exporting the output directory {path} of {instance}",
            "no instance of the run captured it when it ended",
            "name an instance and an output directory that its manifest declares",
        )

    @_guarded
    def export_output_directory(
        self, instance: str, path: str, out: Path | str
    ) -> tuple[CitedObjectReference, TarReport]:
        """Write an output directory as the deterministic tar file of S7A 7A.2 to the new
        file `out`, and return the tree's reference and the report.

        Raises:
            Refused: the run holds no such tree (`output_directory_unknown`,
                `output_directory_refused`), or `out` exists (`output_exists`).
        """
        reference = self._output_directory_reference(instance, path)
        nodes = self._tree_hierarchy(reference)
        destination = Path(out)
        with reading(f"writing {destination}"):
            try:
                descriptor = os.open(
                    destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644
                )
            except FileExistsError:
                refuse(
                    "output_exists",
                    f"export to {destination}",
                    "the file exists already",
                    "choose a new file name, or remove the file",
                )
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    report = write_tree_tar(stream, nodes, self._source.objects)
            except BaseException:
                destination.unlink(missing_ok=True)
                raise
        return reference, report

    @_guarded
    def checkpoints(self) -> list[CheckpointInfo]:
        """Every checkpoint published in the run's journals, in order."""
        return [info for info, _ in self._published()]

    @_guarded
    def checkpoint(self, name: str) -> CheckpointView:
        """A checkpoint by name or content digest, with its state and snapshots.

        Raises:
            Refused: the run has no such checkpoint, or the name is ambiguous
                (`checkpoint_ambiguous`: open it by digest).
        """
        info, cited_object = self.find_checkpoint(name)
        checkpoint = Checkpoint.from_document(self._source.get_json(cited_object))
        return CheckpointView._of(
            info=info,
            lock_digest=checkpoint.lock_digest,
            state=cast(
                Mapping[str, JsonValue],
                read_state(self._source, checkpoint),
            ),
            components={
                name: Capture(
                    capture.capture,
                    None if capture.snapshot is None else str(capture.snapshot.digest),
                    dict(capture.entries),
                    {
                        path: str(tree.digest)
                        for path, tree in capture.directories.items()
                    },
                )
                for name, capture in checkpoint.components.items()
            },
            recording=checkpoint.recording,
            excluded=checkpoint.excluded,
            objects=self._source.objects,
            manifests={
                name: capture.snapshot
                for name, capture in checkpoint.components.items()
            },
            trees={
                name: dict(capture.directories)
                for name, capture in checkpoint.components.items()
            },
        )

    @_guarded
    def derive_source(self, name: str) -> tuple[DeriveSource, AttemptEngineering]:
        """The checkpoint `name` as a source to derive a new run from, with the
        engineering settings its attempt journaled."""
        from awere.attempt.netrecovery import committed_network, records_after
        from awere.attempt.preparation import DeriveSource, journaled_engineering
        from awere.lock.lock import Lock

        info, cited_object = self.find_checkpoint(name)
        attempt = dict(self._source.attempts())[info.attempt]
        published = Published(
            Checkpoint.from_document(self._source.get_json(cited_object)), cited_object
        )
        lock = Lock.from_document(
            self._source.get_json(cited_object_from(attempt["lock"]))
        )
        source = DeriveSource(
            self._source.objects,
            published,
            lock,
            self.run_id,
            export_digest=self.content_root,
            protect_data=self.protect_data,
            containment_tags=probe_failure_tags(self.tags),
            created=self.created(),
            batches=lambda: batches_of(self._source),
            network=committed_network(
                self._source,
                after=(info.attempt, info.sequence),
                include_package_sources=frozenset(
                    cast(Mapping[str, object], lock.network.get("packages", {}))
                ),
            ),
            effects=records_after(self._source, info.attempt, info.sequence),
            substitution_checks=cast(
                Mapping[str, str], attempt.get("substitution_checks", {})
            ),
        )
        return source, journaled_engineering(self._source, attempt)

    @_guarded
    def committed_network(self) -> tuple[tuple[str, NetworkPayload], ...]:
        """The `run.network` records of the executions the run committed, in every
        attempt of its history, which a rerun's `recorded` routes serve."""
        from awere.attempt.netrecovery import committed_network

        return committed_network(self._source)

    @_guarded
    def created(self) -> int | None:
        """Run creation time in nanoseconds since the epoch, if the source keeps it."""
        return self._source.created()

    @_guarded
    def substitution_checks(self) -> list[tuple[str, Mapping[str, str]]]:
        """The `substitution_checks` of each attempt, as `(attempt, checks)` (S9
        9.8)."""
        return [
            (
                attempt_id,
                cast(Mapping[str, str], attempt.get("substitution_checks", {})),
            )
            for attempt_id, attempt in self._source.attempts()
        ]

    @_guarded
    def body(self, ref: NetworkPayload) -> bytes:
        """The bytes of a body object of a `run.network` record."""
        from awere.attempt.netrecovery import cited_object_from_ref

        return self._source.objects.get(cited_object_from_ref(ref))

    @_guarded
    def find_checkpoint(self, name: str) -> tuple[CheckpointInfo, CitedObjectReference]:
        found = [
            (info, cited_object)
            for info, cited_object in self._published()
            if name in (info.name, info.content_digest)
        ]
        digests = sorted({info.content_digest for info, _ in found})
        if len(digests) > 1:
            refuse(
                "checkpoint_ambiguous",
                f"use of checkpoint {name}",
                "more than one checkpoint of the run has this name",
                "open it by its content digest: " + ", ".join(digests),
            )
        if found:
            info, cited_object = found[0]
            # The object store verifies the bytes against the object's digest;
            # the record must name that same document (S7 7.3.5).
            if cited_object.digest != info.content_digest:
                refuse(
                    "checkpoint_digest_mismatch",
                    f"use of checkpoint {name}",
                    f"the run's record names checkpoint {info.name!r} with digest "
                    f"{info.content_digest}, but the document it points to has "
                    f"digest {cited_object.digest}",
                    "the run's records contradict each other; use an intact copy "
                    "of the run",
                    RefusalClass.VALIDITY,
                )
            return info, cited_object
        refuse(
            "checkpoint_unknown",
            f"use of checkpoint {name}",
            "the run has no checkpoint with this name or digest",
            "name one of: " + (", ".join(c.name for c in self.checkpoints()) or "none"),
        )

    def _published(self) -> list[tuple[CheckpointInfo, CitedObjectReference]]:
        if isinstance(self._source, CheckpointFileSource):
            return [(self._source.info(), self._source.mounted.checkpoint)]
        if self._checkpoints is None:
            found: list[tuple[CheckpointInfo, CitedObjectReference]] = []
            for attempt_id, attempt in self._source.attempts():
                start = cast(Mapping[str, JsonValue], attempt["start"])
                if start["kind"] == "derived":
                    found.append(self._derived_start(attempt_id, start))
                for sequence, record in self._source.iterate(
                    attempt_id, only=(CHECKPOINT_PUBLISHED,)
                ):
                    payload = record.payload
                    cited_object = cited_object_from(payload["checkpoint"])
                    found.append(
                        (
                            CheckpointInfo(
                                name=cast(str, payload["name"]),
                                content_digest=cast(str, payload["content_digest"]),
                                kind=cast(str, payload["kind"]),
                                attempt=attempt_id,
                                sequence=sequence,
                                cut=cast(Mapping[str, JsonValue], payload["cut"]),
                            ),
                            cited_object,
                        )
                    )
            self._checkpoints = found
        return self._checkpoints

    def _derived_start(
        self, attempt_id: str, start: Mapping[str, JsonValue]
    ) -> tuple[CheckpointInfo, CitedObjectReference]:
        """The checkpoint a derived attempt starts from, `start`. The derive wrote
        it; it is not published by the run's journal."""
        cited_object = cited_object_from(start["checkpoint"])
        cut = Checkpoint.from_document(self._source.get_json(cited_object)).cut
        return (
            CheckpointInfo(
                name=cast(str, start["name"]),
                content_digest=cast(str, start["content_digest"]),
                kind="derived_start",
                attempt=attempt_id,
                sequence=0,
                cut=cut,
            ),
            cited_object,
        )


def _attempt_info(
    attempt_id: str,
    document: Mapping[str, object],
    objects: ObjectStore,
    framework_version: str | None = None,
    framework_digest: str | None = None,
    hosts: tuple[Mapping[str, JsonValue], ...] = (),
    containment: Mapping[str, JsonValue] | None = None,
    outputs: tuple[Mapping[str, JsonValue], ...] = (),
) -> AttemptInfo:
    return AttemptInfo(
        id=attempt_id,
        number=cast(int, document["number"]),
        state=cast(str, document["state"]),
        start=cast(Mapping[str, JsonValue], document["start"]),
        end=None
        if document.get("end") is None
        else end_from_document(cast(Mapping[str, JsonValue], document["end"])),
        hold=None
        if document.get("hold") is None
        else hold_from_document(
            cast(Mapping[str, JsonValue], document["hold"]), objects
        ),
        tags=tuple(cast(list[str], document.get("tags", []))),
        engineering=cast(Mapping[str, JsonValue], document.get("engineering", {})),
        document=cast(Mapping[str, JsonValue], document),
        framework_version=framework_version,
        framework_digest=framework_digest,
        hosts=hosts,
        containment=containment or {},
        outputs=outputs,
    )


def recording_reader_for(
    history: RunHistory,
    *,
    lock: Lock | None = None,
) -> Callable[[str, bool], RecordingObjects]:
    """Read selected routes from one history, scanning its journals on first use."""
    from awere.attempt.netrecovery import committed_network

    @functools.cache
    def records() -> tuple[
        Lock,
        tuple[tuple[str, NetworkPayload], ...],
        dict[tuple[str, str], tuple[int, int]] | None,
    ]:
        recorded = history.lock() if lock is None else lock
        packages = frozenset(
            cast(dict[str, JsonValue], recorded.network.get("packages", {}))
        )
        if history.kind == "checkpoint_file":
            return recorded, (), None
        source = history._source
        return (
            recorded,
            committed_network(source, include_package_sources=packages),
            batches_of(source),
        )

    @_guarded
    def read(active: RunHistory, route: str, cached: bool) -> RecordingObjects:
        lock, committed, batches = records()
        return suffix_recording(
            lock, route, active.run_id, committed, batches, active.body, cached=cached
        )

    return functools.partial(read, history)


def source_recording(
    history: RunHistory, route: str, *, cached: bool = False
) -> RecordingObjects:
    """Read the list and bodies of a source route without copying them to a store."""
    return recording_reader_for(history)(route, cached)


def open_export_history(path: Path, key: str | None) -> RunHistory:
    """A `RunHistory` of the run of a run export; the run export is closed
    when opening the history fails."""
    source = open_export_run(path, key)
    try:
        with reading(f"opening run export {path}"):
            return RunHistory._of(source, "run_export", path)
    except BaseException:
        source.close()
        raise


def open_run(
    path: Path | str, *, run_id: str | None = None, key: str | None = None
) -> RunHistory:
    """Open a run for reading: a working store or a run export.

    `path` is the run directory that `start` was given (or its working store), an
    run export file or a checkpoint file. `run_id`, when given, must be the
    id of the run the path holds. `key` (64 hexadecimal digits) opens an encrypted run export or
    checkpoint file. A checkpoint file has its one checkpoint (`checkpoint`
    reads it), its lock and origin, and no attempts or trajectory.

    Raises:
        Refused: nothing readable is at `path`, the run export does not verify, or
            `run_id` names another run.
    """
    location = Path(path)
    export_key(key)  # refuses a malformed key, whatever the path holds
    kind = source_kind(location)
    if kind == "checkpoint_file":
        source = CheckpointFileSource(location, export_key(key))
        try:
            with reading(f"opening checkpoint file {location}"):
                history = RunHistory._of(source, "checkpoint_file", location)
        except BaseException:
            source.close()
            raise
        if run_id is not None and run_id != history.run_id:
            history.close()
            refuse(
                "run_unknown",
                f"reading {location}",
                f"the checkpoint file holds run {history.run_id}, not {run_id}",
                "drop `run_id`, or name the run it holds",
                RefusalClass.VALIDITY,
            )
        return history
    if kind == "run_directory":
        directory = store_directory(location)
        assert directory is not None
        try:
            store = RunStore(directory, read_only=True)
            try:
                history = RunHistory._of(StoreSource(store), "run_directory", location)
            except BaseException:
                store.close()
                raise
        except (StorageError, OSError, KeyError, ValueError) as error:
            older = version_refusal(error, f"opening {location}")
            if older is not None:
                raise older from error
            refuse(
                "store_unreadable",
                f"opening {location}",
                str(error),
                "check that it is a working store of a contract 1.0 run",
            )
        if run_id is not None and run_id != history.run_id:
            history.close()
            refuse(
                "run_unknown",
                f"reading {location}",
                f"the run directory holds run {history.run_id}, not {run_id}",
                "drop `run_id`, or name the run it holds",
                RefusalClass.VALIDITY,
            )
        return history
    history = open_export_history(location, key)
    if run_id is not None and run_id != history.run_id:
        history.close()
        refuse(
            "run_unknown",
            f"reading {location}",
            f"the run export holds run {history.run_id}, not {run_id}",
            "drop `run_id`, or name the run it holds",
            RefusalClass.VALIDITY,
        )
    return history


def _bind_export_root(origin: Origin, candidate: Path, root: str | None) -> None:
    """A non-null `source_export_root` binds (S7 7.3.5 item 5): a source that is a
    run export has that content root; a working store or checkpoint file has none
    to compare."""
    expected = origin.source_export_root
    if expected is not None and root is not None and root != expected:
        refuse(
            "source_export_root_mismatch",
            f"the source of derived run {origin.source_run_id}",
            f"the run export {candidate.name} has the content root {root}, and the"
            f" origin names the source export {expected}",
            "import the run export the run was derived from",
            RefusalClass.VALIDITY,
        )


def _verified_source(
    candidate: Path, derived: Origin, key: str | None
) -> tuple[bool, Origin | None, str | None, str | None, dict[str, JsonValue] | None]:
    """Whether `candidate` holds the source run of `derived` with its source
    checkpoint, that run's origin (None for a fresh run), why a candidate could not
    be read (it is not a copy of that run or checkpoint: no problem; it needs a key,
    or it is damaged), its content root when it is a run export, and the
    instances' configurations in the source lock."""
    try:
        with open_run(candidate, run_id=derived.source_run_id, key=key) as history:
            if not any(
                info.content_digest == derived.source_checkpoint
                for info, _ in history._published()
            ):
                return False, None, None, None, None
            root = (
                history.content_root
                if isinstance(history._source, ExportSource)
                else None
            )
            lock = history._lock_of(derived.source_lock_digest)
            configs = (
                None
                if lock is None
                else {name: i.config for name, i in lock.instances.items()}
            )
            return True, history.origin, None, root, configs
    except Refused as refused:
        if refused.refusal.code == "run_unknown":
            return False, None, None, None, None
        why = refused.refusal.why
        if "encrypted" in why:
            needed = (
                "it is encrypted: pass `--key`"
                if key is None
                else "it is encrypted under another key: pass `--key` with the right one"
            )
            return False, None, f"{candidate.name}: {needed}", None, None
        damaged = f"{candidate.name} is damaged: verify or re-import it"
        return False, None, damaged, None, None


def inspect(
    path: Path | str, *, run_id: str | None = None, key: str | None = None
) -> Summary:
    """Summarize a working store, a run export or a checkpoint file.

    The summary lists the run, its attempts and their states, the end condition,
    holds, checkpoints, tags and origin, and the lock digest. It reads the
    run's records but does not replay them; `RunHistory.trajectory` verifies.
    A checkpoint file is verified completely. `run_id` selects the run of an
    run export, as for `open_run`; a checkpoint file has one run and takes none.

    Raises:
        Refused: as for `open_run`, or `run_id` is given for a checkpoint file.
    """
    location = Path(path)
    if run_id is not None:
        export_key(key)
        if source_kind(location) == "checkpoint_file":
            refuse(
                "run_not_selectable",
                f"inspection of {location} for run {run_id}",
                "a checkpoint file holds the one checkpoint of one run; there is"
                " no run to select",
                "drop `run_id`",
                RefusalClass.VALIDITY,
            )
    with open_run(location, run_id=run_id, key=key) as history:
        return summarize_history(history)


def summarize_history(history: RunHistory) -> Summary:
    """Summarize the source already held open by the history."""
    source = history._source
    if isinstance(source, CheckpointFileSource):
        mounted = source.mounted
        return Summary(
            kind="checkpoint_file",
            run_id=history.run_id,
            lock_digest=mounted.lock_digest,
            state="checkpoint",
            end=None,
            holds=(),
            attempts=(),
            checkpoints=(source.info(),),
            tags=(),
            origin=history.origin,
            protect_data=mounted.protect_data,
            content_root=history.content_root,
            source_export_root=mounted.source_export_root,
        )
    report = _export_report(history)
    attempts = tuple(history.attempts())
    latest = attempts[-1] if attempts else None
    return Summary(
        kind=history.kind,
        run_id=history.run_id,
        lock_digest=history.lock().digest,
        state="created" if latest is None else latest.state,
        end=None if latest is None else latest.end,
        holds=tuple(a.hold for a in attempts if a.hold is not None),
        attempts=attempts,
        checkpoints=tuple(history.checkpoints()),
        tags=history.tags,
        origin=history.origin,
        protect_data=history.protect_data,
        content_root=history.content_root,
        framework_version=history.framework_version,
        framework_digest=history.framework_digest,
        rerun_of=history.rerun_of,
        completeness=report[0],
        warnings=report[1],
        counts=report[2],
        notices=history.notices,
        failed_calls=history.failed_calls(),
    )


def _export_report(
    history: RunHistory,
) -> tuple[
    Mapping[str, JsonValue] | None,
    tuple[Mapping[str, JsonValue], ...] | None,
    Mapping[str, JsonValue] | None,
]:
    """The completeness, warnings and counts of a run export, as verified."""
    source = history._source
    if not isinstance(source, ExportSource):
        return None, None, None
    evidence = source.evidence
    return evidence.completeness, tuple(evidence.warnings), evidence.counts
