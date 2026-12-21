"""Where a run is read from: a working store, a run export or a checkpoint file (S7 7.4)."""

from __future__ import annotations

import contextlib
from abc import ABC, abstractmethod
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from awere.attempt.payloads import check_payload
from awere.attempt.records import (
    Record,
)
from awere.attempt.store import (
    RunStore,
    cited_object_doc,
    stream_of,
    thaw,
)
from awere.base.canonical import JsonValue, require_canonical_json
from awere.base.refusing import refuse
from awere.base.viewfiles import VIEWS_DIRECTORY, ViewFile, directory_files
from awere.evidence import EvidenceError, EvidenceKind, EvidenceReader, open_evidence
from awere.export.run_export import RunExportError
from awere.runs.objects import MAX_DOCUMENT_BYTES, ExportObjects
from awere.runs.support import version_refusal
from awere.runs.views import CheckpointInfo
from awere.values.common import CitedObjectReference
from awere.values.keys import ExportKey
from awere.values.storage import ObjectStore


class Observed(Protocol):
    """What an observer reads of a run, record by record as it grows (S8 8.1): the
    attempts, their journals from a sequence on, the documents they cite and the view
    files. Every `Source` is one; `RunHistory.observed` hands it out."""

    def attempts(self) -> list[tuple[str, dict[str, object]]]: ...

    def iterate(
        self,
        attempt_id: str,
        start: int = 1,
        only: Collection[str] | None = None,
    ) -> Iterator[tuple[int, Record]]: ...

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue: ...

    def view_files(self) -> list[ViewFile]: ...


class Source(ABC):
    """A run's records and documents, from a working store or a run export."""

    objects: ObjectStore

    @abstractmethod
    def run(self) -> tuple[str, dict[str, object]]: ...

    @abstractmethod
    def attempts(self) -> list[tuple[str, dict[str, object]]]: ...

    @abstractmethod
    def iterate(
        self,
        attempt_id: str,
        start: int = 1,
        only: Collection[str] | None = None,
    ) -> Iterator[tuple[int, Record]]: ...

    @abstractmethod
    def get_json(self, cited_object: CitedObjectReference) -> JsonValue: ...

    @abstractmethod
    def close(self) -> None: ...

    def view_files(self) -> list[ViewFile]:
        """The view files of the run (S8): none unless the source holds some."""
        return []

    def created(self) -> int | None:
        """When the run record was created (ns since the epoch), if the source
        keeps it."""
        return None

    def read(self, attempt_id: str, start: int = 1) -> list[tuple[int, Record]]:
        return list(self.iterate(attempt_id, start))


class StoreSource(Source):
    """A working store, read-only."""

    def __init__(self, store: RunStore) -> None:
        self.store = store
        self.objects = store.storage.objects

    def run(self) -> tuple[str, dict[str, object]]:
        return self.store.run()

    def created(self) -> int | None:
        return self.store.created()

    def attempts(self) -> list[tuple[str, dict[str, object]]]:
        return self.store.attempts()

    def iterate(
        self,
        attempt_id: str,
        start: int = 1,
        only: Collection[str] | None = None,
    ) -> Iterator[tuple[int, Record]]:
        return self.store.iterate(attempt_id, start, only)

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue:
        return self.store.get_json(cited_object)

    def close(self) -> None:
        self.store.close()

    def view_files(self) -> list[ViewFile]:
        return directory_files(self.store.root.parent / VIEWS_DIRECTORY, self.run()[0])


@dataclass(frozen=True, slots=True)
class CheckpointMaterial:
    """What a checkpoint file of a run export's checkpoint is written from."""

    run_id: str
    objects: ObjectStore
    checkpoint: CitedObjectReference
    lock: CitedObjectReference
    origin: Mapping[str, object] | None
    protect_data: bool
    export_root: str
    substitution_checks: Mapping[str, str]
    containment_tags: tuple[str, ...] = ()


class ExportSource(Source):
    """One run of an opened run export."""

    def __init__(self, evidence: EvidenceReader, run_id: str) -> None:
        self.evidence = evidence
        self.run_id = run_id
        self.objects = ExportObjects(evidence)
        self._documents: list[Mapping[str, JsonValue]] | None = None

    def _metadata(self, kind: str) -> list[Mapping[str, JsonValue]]:
        if self._documents is None:  # the archive is immutable: read once
            self._documents = [
                cast(Mapping[str, JsonValue], thaw(record.document))
                for record in self.evidence.records(kind=EvidenceKind.METADATA)
            ]
        return [d for d in self._documents if d["kind"] == kind]

    def run(self) -> tuple[str, dict[str, object]]:
        for document in self._metadata("run"):
            if document["identity"] == self.run_id:
                return self.run_id, cast(dict[str, object], document["payload"])
        raise EvidenceError(f"the run export has no run record for {self.run_id}")

    def created(self) -> int | None:
        for document in self._metadata("run"):
            if document["identity"] == self.run_id:
                return cast(int, document["created_at_unix_ns"])
        return None

    def attempts(self) -> list[tuple[str, dict[str, object]]]:
        found = [
            (cast(str, d["identity"]), cast(dict[str, object], d["payload"]))
            for d in self._metadata("attempt")
        ]
        return sorted(found, key=lambda item: cast(int, item[1]["number"]))

    def iterate(
        self,
        attempt_id: str,
        start: int = 1,
        only: Collection[str] | None = None,
    ) -> Iterator[tuple[int, Record]]:
        for row in self.evidence.records(
            kind=EvidenceKind.JOURNAL_RECORD,
            stream_id=stream_of(attempt_id).value,
        ):
            document = row.document
            sequence = cast(int, document["sequence"])
            kind = cast(str, document["record_type"])
            if sequence >= start and (only is None or kind in only):
                payload = cast(Mapping[str, JsonValue], thaw(document["payload"]))
                check_payload(kind, cast(int, document["record_version"]), payload)
                yield sequence, Record(kind, payload)

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue:
        return thaw(
            self.evidence.read_cited_document(
                cited_object, max_bytes=MAX_DOCUMENT_BYTES
            )
        )

    def close(self) -> None:
        self.evidence.close()

    def view_files(self) -> list[ViewFile]:
        return self.evidence.view_files()


class CheckpointFileSource(Source):
    """An opened checkpoint file: one checkpoint, its lock and origin, and no
    attempts or journals (S7 7.4.5)."""

    def __init__(self, path: Path, key: ExportKey | None) -> None:
        from awere.export.checkpoint_file import open_checkpoint_file

        self._stack = contextlib.ExitStack()
        with _checkpoint_file_refusals(path):
            self.mounted = self._stack.enter_context(open_checkpoint_file(path, key))
        self.objects = self.mounted.objects
        self.document = cast(
            Mapping[str, JsonValue],
            thaw(document_of(self.objects, self.mounted.checkpoint)),
        )

    def info(self) -> CheckpointInfo:
        document = self.document
        return CheckpointInfo(
            name=self.mounted.name,
            content_digest=self.mounted.content_digest,
            kind=cast(str, document["kind"]),
            attempt=cast(str, document["attempt_id"]),
            sequence=0,
            cut=cast(Mapping[str, JsonValue], document["cut"]),
        )

    def run(self) -> tuple[str, dict[str, object]]:
        origin = self.mounted.origin
        return cast(str, self.document["run_id"]), {
            "lock": cited_object_doc(self.mounted.lock),
            "origin": None if origin is None else thaw(origin),
            "protect_data": self.mounted.protect_data,
            "tags": list(self.mounted.containment_tags),
        }

    def attempts(self) -> list[tuple[str, dict[str, object]]]:
        return []

    def iterate(
        self,
        attempt_id: str,
        start: int = 1,
        only: Collection[str] | None = None,
    ) -> Iterator[tuple[int, Record]]:
        return iter(())

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue:
        return thaw(require_canonical_json(self.objects.get_document(cited_object)))

    def close(self) -> None:
        self._stack.close()


@contextlib.contextmanager
def _checkpoint_file_refusals(path: Path) -> Iterator[None]:
    """Refuse a checkpoint file that cannot be opened, with the fix."""
    try:
        yield
    except RunExportError as error:
        older = version_refusal(error, f"opening checkpoint file {path}")
        if older is not None:
            raise older from error
        refuse(
            "checkpoint_file_unreadable",
            f"opening checkpoint file {path}",
            str(error),
            "check the file; an encrypted file needs its key (`--key`)",
        )


def open_export_run(path: Path, key: str | None) -> ExportSource:
    """Open and verify a run export; read its one run."""
    try:
        evidence = open_evidence(path, key=key)
    except (EvidenceError, RunExportError) as error:
        older = version_refusal(error, f"opening run export {path}")
        if older is not None:
            raise older from error
        refuse(
            "run_export_unreadable",
            f"opening run export {path}",
            str(error),
            "check the file; an encrypted run export needs its key (`--key`)",
        )
    try:
        return ExportSource(evidence, evidence.run_id)
    except BaseException:
        evidence.close()
        raise


def document_of(objects: ObjectStore, cited_object: CitedObjectReference) -> object:
    from awere.base.canonical import require_canonical_json

    return require_canonical_json(objects.get_document(cited_object))
