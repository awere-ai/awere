"""Loading a run export as an ordinary run of an experiment directory (S7 7.4.9).

A run export is evidence: its records and objects, verified. `load_run` writes them
into a new working store, so that the run is a local run like any other (it can be
read, restored, derived from, rerun and exported again). The records are written as
they were recorded, with their revisions, sequences and wall-clock times, and the
journal's chained digest is recomputed on the way, so that exporting the loaded run
gives the run export that was loaded (the same content root).
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from awere.attempt.store import RunStore, stream_of, thaw
from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.experiment_layout import RUN_SCHEMAS, STORE
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.base.schema import schema_from_value
from awere.base.viewfiles import SUFFIX, VIEWS_DIRECTORY
from awere.evidence import EvidenceKind
from awere.runs.sources import ExportSource, open_export_run
from awere.runs.support import reading
from awere.schemas.pool import SchemaPool
from awere.storage.objects.store import OBJECT_SCHEME
from awere.storage.retention import stored_objects
from awere.values.common import (
    CitedObjectReference,
    FrozenMap,
    Sha256Digest,
    freeze_portable,
)
from awere.values.storage import (
    AttemptId,
    JournalRecord,
    MetadataKind,
    MetadataRecord,
    RunId,
)

JOURNAL_BATCH = 500
"""Journal records appended to the store in one transaction."""


@dataclass(frozen=True, slots=True)
class LoadedRun:
    """What `load_run` wrote."""

    run_id: str
    content_root: str
    """The content root of the run export that was loaded."""
    objects: int
    """The objects the run's store holds."""


def _frozen(value: object) -> FrozenMap:
    return cast(FrozenMap, freeze_portable(value))


def load_run(
    archive: Path | str, run_directory: Path | str, *, key: str | None = None
) -> LoadedRun:
    """Write the run of the run export `run export` into the new run directory
    `run_directory/store`.

    The export is verified first (an encrypted one needs `key`). Objects are copied
    through the store's own interface, streaming; a run export holds only the
    objects its records own (S7 7.4.4).

    Raises:
        Refused: the export does not verify or cannot be read, or the directory
            already holds a run.
    """
    source = open_export_run(Path(archive), key)
    try:
        return _load(source, Path(run_directory))
    finally:
        source.close()


def _load(source: ExportSource, directory: Path) -> LoadedRun:
    stopped = f"loading the run export into {directory}"
    with reading(stopped):
        run_id, run = source.run()
        attempts = source.attempts()
    if (directory / STORE).exists():
        refuse(
            "run_exists",
            stopped,
            "the directory holds a run already",
            "initialize a new directory",
            RefusalClass.ENGINEERING,
        )
    directory.mkdir(parents=True, exist_ok=True)
    with reading(stopped), RunStore(directory / STORE) as store:
        store.claim()
        objects = store.storage.objects
        for reference in source.evidence.objects():
            # Streamed page by page and verified against the digest and size.
            objects.copy_from(
                source.objects,
                CitedObjectReference(
                    OBJECT_SCHEME,
                    reference.digest,
                    digest=reference.digest,
                    size=reference.size,
                ),
            )
        _metadata(source, store)
        for attempt_id, _ in attempts:
            _journal(source, store, attempt_id)
        kept = sum(1 for _ in stored_objects(store.storage))
    _schemas(source, directory)
    _views(source, directory)
    return LoadedRun(run_id, source.evidence.content_root, kept)


def _views(source: ExportSource, directory: Path) -> None:
    """Write the view files the run export lists back beside the run, as a run that
    wrote them leaves them (S8 8.2). They were verified with the export."""
    for file in source.view_files():
        target = (
            directory
            / VIEWS_DIRECTORY
            / file.attempt.rpartition(":")[2]
            / (file.instance + SUFFIX)
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        with file.open() as stream, target.open("xb") as written:
            shutil.copyfileobj(stream, written)


def _schemas(source: ExportSource, directory: Path) -> None:
    """Place the schemas the run export carries in the run directory, as a run that
    starts here records them (`awere.localrun.run.record_schemas`)."""
    documents = [
        schema_from_value(cast(JsonValue, parse_json_bytes(data)))
        for _, data in source.evidence.schema_documents()
    ]
    SchemaPool(directory / RUN_SCHEMAS).add(documents, f"the run directory {directory}")


def _metadata(source: ExportSource, store: RunStore) -> None:
    """Create the run and attempt records as recorded: revision, times and schema
    version included."""
    for record in source.evidence.records(kind=EvidenceKind.METADATA):
        document = cast(Mapping[str, object], thaw(record.document))
        kind = MetadataKind(cast(str, document["kind"]))
        identity = cast(str, document["identity"])
        store.create_recorded(
            MetadataRecord(
                RunId(identity) if kind is MetadataKind.RUN else AttemptId(identity),
                kind,
                cast(int, document["revision"]),
                cast(int, document["created_at_unix_ns"]),
                cast(int, document["updated_at_unix_ns"]),
                _frozen(document["payload"]),
                cast(int, document["record_version"]),
            )
        )


def _journal(source: ExportSource, store: RunStore, attempt_id: str) -> None:
    """Append the records of one attempt's journal as recorded (sequence, schema
    version and creation time), in order and in batches."""
    stream = stream_of(attempt_id)
    batch: list[JournalRecord] = []
    for row in source.evidence.records(
        kind=EvidenceKind.JOURNAL_RECORD, stream_id=stream.value
    ):
        document = cast(Mapping[str, object], thaw(row.document))
        batch.append(
            JournalRecord(
                stream,
                cast(int, document["sequence"]),
                cast(str, document["record_type"]),
                _frozen(document["payload"]),
                Sha256Digest(cast(str, document["payload_digest"])),
                cast(int, document["created_at_unix_ns"]),
                cast(int, document["record_version"]),
            )
        )
        if len(batch) >= JOURNAL_BATCH:
            store.append_recorded(batch)
            batch = []
    if batch:
        store.append_recorded(batch)
