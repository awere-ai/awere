"""Run export construction (S7 7.4.3, 7.4.4).

A run export holds one complete run, from one working store. The run's
records (its metadata and every attempt's journal) are written under the member
prefix `run/`; objects are selected by role (`awere.export.roles`). Every checkpoint a journal publishes is carried: its
`run.checkpoint_published` record owns it.
"""

from __future__ import annotations

import hashlib
import time
import warnings
import zipfile
from collections.abc import Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from awere.base.canonical import canonical_bytes, parse_json_bytes
from awere.base.versions import version_error
from awere.base.viewfiles import VIEWS_DIRECTORY, directory_files
from awere.export.completeness import (
    FAILURE,
    LockFacts,
    PayloadTally,
    RunFacts,
    completeness_of,
    has_host_log,
    lock_projection,
    lock_schema_digests,
)
from awere.export.container import (
    CHUNK,
    RUN_PREFIX,
    SCHEMAS_PREFIX,
    STRUCTURAL_LIMIT,
    in_path_order,
    object_path,
    schema_member,
    structural_file,
    write_bytes,
    write_segments,
    zip_info,
)
from awere.export.documents import (
    journal_record_document,
    metadata_document,
)
from awere.export.protection import (
    ExportProtection,
    recorded_protection,
)
from awere.export.publication import (
    export_parent,
    is_within,
    publish_export,
    remove_temporary,
    staging,
)
from awere.export.references import check_run_references
from awere.export.roles import (
    OwnedObjects,
    document_reader,
    family_roots,
    journal_roots,
)
from awere.export.run_export import (
    RUN_EXPORT_FORMAT,
    RUN_EXPORT_ROOT,
    RUN_EXPORT_VERSION,
    RunExportError,
    RunExportReport,
)
from awere.export.sealing import ENVELOPE_PATH, Members, envelope_document
from awere.export.views import write_views
from awere.storage import LocalStorage
from awere.storage.core.codec import parse_cited_object
from awere.storage.objects.store import OBJECT_SCHEME
from awere.storage.repositories.history_index import (
    chain_start,
    chain_step,
    indexed_cut,
)
from awere.values.common import CitedObjectReference, FrozenMap, Sha256Digest
from awere.values.errors import ObjectIntegrityError
from awere.values.storage import (
    RUN_METADATA_VERSION,
    JournalRecord,
    JournalStreamId,
    MetadataKind,
    cited_object_document,
)
from awere.version import __version__

_JOURNAL_PAGE = 512


@dataclass(frozen=True, slots=True)
class _Entry:
    path: str
    kind: str
    digest: str
    size: int
    record_count: int

    def document(self) -> dict[str, object]:
        return {
            "path": self.path,
            "kind": self.kind,
            "digest": self.digest,
            "size": self.size,
            "record_count": self.record_count,
        }


def create_run_export(
    storage_root: Path,
    output: Path,
    *,
    protection: ExportProtection = ExportProtection(),
    schemas: Path | None = None,
    views: bool = False,
    project_protect_data: bool = False,
) -> RunExportReport:
    """Create one failure-atomic run export of the run of a query-only
    working store.

    The run export holds the store's one run as a complete run: its run and attempt
    records with their locks, its origin and every attempt's journal as recorded,
    with every object the records own by role (S7 7.4.4). Every checkpoint a
    journal publishes is carried, a derived run's starting checkpoint included.
    It carries no component code (S7 7.2.2), and it carries the schemas its locks
    name, but the built-ins, from `schemas` (the run directory's `schemas/`).

    Args:
        storage_root: The working store.
        views: Add the view files beside the store (`views/`) as an optional
            inventory, outside the causal closure (S8 8.2).
        schemas: The directory of the schemas the run carries.
        protection: The run export key, which encrypts the run export, and
            weaker choices for protected exports; applying one warns and tags the run export.

    Raises:
        RunExportError: If the store does not hold exactly one contract 1.0
            run, protection applies and neither a key nor an unprotected run export was given, or
            encryption needs the required cryptography dependency.
    """
    if not isinstance(storage_root, Path):
        raise TypeError("a run export requires one pathlib.Path store")
    if not isinstance(output, Path):
        raise TypeError("run export paths must be pathlib.Path values")
    if output.exists() or output.is_symlink():
        raise RunExportError("run export output already exists")
    if schemas is None:
        schemas = storage_root.parent / "schemas"
    sources = (storage_root.resolve(strict=True),)
    for source in sources:
        if not source.is_dir():
            raise RunExportError("run export source must be a directory")
    output_parent = export_parent(RunExportError, output)
    if not output_parent.is_dir():
        raise RunExportError("run export output parent is not a directory")
    final_output = (output_parent / output.name).resolve(strict=False)
    if final_output.parent != output_parent:
        raise RunExportError("run export output path is not normalized")
    if final_output.exists() or final_output.is_symlink():
        raise RunExportError("run export output already exists")
    if any(is_within(final_output, source) for source in sources):
        raise RunExportError("run export output must be outside the source root")
    workspace = staging(output_parent)
    temporary = Path(workspace.name) / "archive.partial"
    try:
        temporary.touch(mode=0o600, exist_ok=False)
        # The sources are read, never written (S7 7.4.1): a stopped store is opened
        # immutable, a live one as a snapshot under a read mark.
        with ExitStack() as stack:
            stores: list[LocalStorage] = []
            for source in sources:
                storage = stack.enter_context(LocalStorage(source, read_only=True))
                stack.enter_context(storage.objects.verification_scope())
                stack.enter_context(storage.read_snapshot())
                stores.append(storage)
            exporter = _Exporter(
                tuple(stores),
                protection,
                schemas,
                sources[0].parent / VIEWS_DIRECTORY if views else None,
                project_protect_data,
            )
            report = exporter.write(temporary)
        publish_export(RunExportError, temporary, final_output, output_parent)
        return report
    except BaseException:
        remove_temporary(RunExportError, temporary)
        raise
    finally:
        workspace.cleanup()


def _run_record(storage: LocalStorage) -> tuple[str, FrozenMap]:
    records = storage.metadata.list(MetadataKind.RUN)
    if len(records) != 1:
        raise RunExportError(
            "a run export exports complete runs; the working store must hold exactly "
            "one run record"
        )
    if records[0].record_version != RUN_METADATA_VERSION:
        raise version_error(
            "awere.run-metadata", records[0].record_version, RunExportError
        )
    return records[0].identity.value, records[0].payload


def _require_origin(run: FrozenMap) -> None:
    """Refuse a run whose origin is not a contract 1.0 origin.

    A derived run's origin names its source checkpoint; the derived run's
    journal owns its starting checkpoint by role.
    """
    origin = run.get("origin")
    if origin is not None and (
        not isinstance(origin, FrozenMap) or origin.get("format") != "awere.origin"
    ):
        raise RunExportError(
            "the run's origin is not a contract 1.0 origin; "
            "export a run with a contract 1.0 origin"
        )


class _Exporter:
    def __init__(
        self,
        stores: tuple[LocalStorage, ...],
        protection: ExportProtection,
        schemas: Path | None = None,
        views: Path | None = None,
        project_protect_data: bool = False,
    ) -> None:
        self.stores = stores
        self.protection = protection
        self.schemas = schemas
        self.views = views
        self.project_protect_data = project_protect_data

    def write(self, path: Path) -> RunExportReport:
        (storage,) = self.stores
        run_id, payload = _run_record(storage)
        protect_data = (
            recorded_protection(RunExportError, payload) or self.project_protect_data
        )
        archive_protection, tags, warning, seal = self.protection.apply(
            RunExportError,
            protect_data,
            "run export",
            host_log=holds_host_log(storage),
        )
        self.owned = OwnedObjects(
            storage.objects, RunExportError, sealed=seal is not None
        )
        with (
            self.owned,
            zipfile.ZipFile(
                path, "w", compression=zipfile.ZIP_STORED, allowZip64=True
            ) as physical,
        ):
            archive: Members = physical
            if seal is not None:
                write_bytes(
                    physical,
                    ENVELOPE_PATH,
                    envelope_document(
                        RUN_EXPORT_FORMAT,
                        RUN_EXPORT_VERSION,
                        protect_data,
                        tags,
                        archive_protection,
                    ),
                )
                archive = seal.writer(physical)
            warnings_list: list[FrozenMap] = []
            writer = _RunWriter(self, archive, RUN_PREFIX, run_id, storage, payload)
            document, fact, run_counts = writer.write()
            schemas = self._write_schemas(archive, writer.schema_digests)
            self._write_objects(archive)
            embedded = len(self.owned)
            objects = write_segments(
                archive,
                "manifest/objects/",
                self.owned.documents(lambda digest: object_path(digest)),
            )
            external = self.owned.external_documents()
            warnings_list.extend(
                FrozenMap(
                    {
                        "kind": "external_object_reference",
                        "object": value,
                        "availability": "not_embedded",
                    }
                )
                for value in external
            )
            view_inventory = None
            if self.views is not None:
                view_inventory = write_views(
                    archive, directory_files(self.views, run_id)
                )
            completeness = completeness_of((fact,), bool(external))
            counts = {
                **run_counts,
                "embedded_objects": embedded,
                "external_objects": len(external),
            }
            content = {
                "run": document,
                "objects": objects,
                "external_objects": external,
                "schemas": schemas,
                "protect_data": protect_data,
                "project_protect_data": self.project_protect_data,
                "protection": archive_protection,
                "tags": tags,
                "completeness": completeness,
                "counts": FrozenMap(counts),
                "views": view_inventory,
                "warnings": tuple(
                    sorted(warnings_list, key=lambda value: canonical_bytes(value))
                ),
            }
            content_root = Sha256Digest.from_bytes(canonical_bytes(content)).value
            created = time.time_ns()
            root = {
                "format": RUN_EXPORT_FORMAT,
                "version": RUN_EXPORT_VERSION,
                "creation": {
                    "created_at_unix_ns": created,
                    "producer": "awere",
                    "producer_version": __version__,
                },
                "content": content,
                "content_root": content_root,
            }
            write_bytes(
                archive,
                RUN_EXPORT_ROOT,
                canonical_bytes(root),
            )
        if warning is not None:
            warnings.warn(warning[0], warning[1], stacklevel=4)
        return RunExportReport(
            content_root,
            created,
            FrozenMap(completeness),
            FrozenMap(counts),
            tuple(content["warnings"]),
            True,
            False,
            None,
            RUN_EXPORT_VERSION,
            protect_data,
            self.project_protect_data,
        )

    def own(
        self, storage: LocalStorage, roots: list[tuple[str, CitedObjectReference]]
    ) -> None:
        """Add role roots found in records of `storage`, remembering their source."""
        if not roots:
            return
        self.owned.source = storage.objects
        self.owned.origin = self.stores.index(storage)
        self.owned.add_all(roots)

    def _write_schemas(
        self, archive: Members, required: Mapping[str, str]
    ) -> list[dict[str, object]]:
        """Write every schema the run's locks name, each checked against the digest
        the lock records; return their entries of the content."""
        entries: list[dict[str, object]] = []
        for key, digest in in_path_order(required):
            path = schema_member(key)
            relative = path.removeprefix(SCHEMAS_PREFIX)
            if self.schemas is None:
                raise RunExportError(
                    f"the run's lock names the schema {key}, and the run directory"
                    " carries no schemas"
                )
            try:
                data = canonical_bytes(
                    parse_json_bytes(structural_file(self.schemas / relative))
                )
            except (OSError, ValueError, RecursionError) as error:
                raise RunExportError(
                    f"the run directory's copy of the schema {key} cannot be read:"
                    f" {error}"
                ) from None
            if Sha256Digest.from_bytes(data).value != digest:
                raise RunExportError(
                    f"the run directory's copy of the schema {key} is not the document"
                    " its lock records"
                )
            write_bytes(archive, path, data)
            entries.append({"path": path, "digest": digest, "size": len(data)})
        return entries

    def _write_objects(self, archive: Members) -> None:
        from awere.export.container import object_compression

        for digest, size, origin in self.owned.rows():
            source = self.stores[origin].objects
            cited_object = CitedObjectReference(
                OBJECT_SCHEME,
                digest,
                digest=digest,
                size=size,
            )
            # The store streams the object page by page and verifies its digest
            # and size after the last chunk (`ObjectReader.chunks`).
            with source.open(cited_object) as reader:
                prefix = reader.read(0, 65536)
                try:
                    with archive.open(
                        zip_info(
                            RunExportError,
                            object_path(digest),
                            compression=object_compression(prefix),
                        ),
                        "w",
                        force_zip64=True,
                    ) as target:
                        for chunk in reader.chunks(CHUNK):
                            target.write(chunk)
                except ObjectIntegrityError as error:
                    raise ObjectIntegrityError(
                        "content-addressed object changed during run export"
                    ) from error


class _RunWriter:
    """Writes one run's records under its member prefix."""

    def __init__(
        self,
        exporter: _Exporter,
        archive: Members,
        prefix: str,
        run_id: str,
        storage: LocalStorage,
        run: FrozenMap,
    ) -> None:
        self.exporter = exporter
        self.archive = archive
        self.prefix = prefix
        self.run_id = run_id
        self.storage = storage
        self.run = run
        self.entries: list[_Entry] = []
        self._tallies: dict[str, PayloadTally] = {}
        self._lock_facts: dict[str, LockFacts] = {}
        self.schema_digests: dict[str, str] = {}
        """The schemas the run's locks name, but the built-ins, by `id@major.minor`."""
        self._read = document_reader(storage.objects)

    def _own(self, roots: list[tuple[str, CitedObjectReference]]) -> None:
        self.exporter.own(self.storage, roots)

    def write(self) -> tuple[dict[str, object], RunFacts, dict[str, int]]:
        storage = self.storage
        _require_origin(self.run)
        streams = storage.journal.list_streams()
        metadata = storage.metadata.list()
        self._write_jsonl(
            "metadata.jsonl",
            "metadata",
            (metadata_document(value) for value in metadata),
        )
        journal_documents: list[dict[str, object]] = []
        for ordinal, summary in enumerate(
            sorted(streams, key=lambda value: value.stream_id.value), start=1
        ):
            path_name = f"journals/{ordinal:06d}.jsonl"
            digest = self._write_journal(
                path_name, summary.stream_id, summary.last_sequence
            )
            journal_documents.append(
                {
                    "stream_id": summary.stream_id.value,
                    "path": self.prefix + path_name,
                    "record_count": summary.record_count,
                    "journal_digest": digest,
                }
            )
        lock_documents = self._lock_documents(metadata)
        run_lock = parse_cited_object(dict(cast(FrozenMap, self.run["lock"]).items()))
        origin = self.run.get("origin")
        document: dict[str, object] = {
            "run_id": self.run_id,
            "lock_digest": next(
                value["content_digest"]
                for value in lock_documents
                if cast(dict[str, object], value["object"])["locator"]
                == run_lock.locator
            ),
            "origin": origin if isinstance(origin, FrozenMap) else None,
            "entries": self._segments(
                "entries",
                (
                    value.document()
                    for value in sorted(self.entries, key=lambda item: item.path)
                ),
            ),
            "journal_streams": self._segments("journal-streams", journal_documents),
            "run_locks": self._segments("run-locks", lock_documents),
        }
        facts = RunFacts.of(
            self.run_id,
            tuple(
                (record.kind.value, record.identity.value, record.payload)
                for record in metadata
            ),
            {value.stream_id.value: value.last_sequence for value in streams},
            self._tallies,
            self._lock_facts,
            storage.objects.get,
        )
        check_run_references(
            facts,
            origin if isinstance(origin, FrozenMap) else None,
            {
                (
                    cast(str, value["content_digest"]),
                    cast(str, cast(dict[str, object], value["object"])["locator"]),
                )
                for value in lock_documents
            },
            storage.objects.get,
        )
        totals: dict[str, int] = {}
        for entry in self.entries:
            totals[entry.kind] = totals.get(entry.kind, 0) + entry.record_count
        counts = {
            "metadata": totals.get("metadata", 0),
            "journal_streams": len(streams),
            "journal_records": totals.get("journal_record", 0),
        }
        return document, facts, counts

    def _segments(
        self, name: str, documents: Iterable[Mapping[str, object]]
    ) -> dict[str, object]:
        """Write one growing list of the run as manifest segments."""
        return write_segments(self.archive, f"{self.prefix}manifest/{name}/", documents)

    def encode_document(self, kind: str, document: Mapping[str, object]) -> bytes:
        """Own the objects of one metadata record; return its run export line.

        The single place where a record of family `kind` reaches the owned
        closure, shared by export and by the evidence citation index.
        """
        self._own(family_roots(kind, document, RunExportError, self._read))
        encoded = canonical_bytes(document) + b"\n"
        if len(encoded) > STRUCTURAL_LIMIT:
            raise RunExportError(
                f"one {kind} record exceeds the bounded structural limit"
            )
        return encoded

    def encode_journal_record(self, record: JournalRecord) -> bytes:
        """Own the objects of one journal record; return its run export line."""
        document = journal_record_document(record)
        self._own(
            journal_roots(
                record.record_type,
                record.payload,
                RunExportError,
                self._read,
                version=record.record_version,
            )
        )
        encoded = canonical_bytes(document) + b"\n"
        if len(encoded) > STRUCTURAL_LIMIT:
            raise RunExportError(
                "one journal record exceeds the bounded structural limit"
            )
        return encoded

    def _write_jsonl(
        self, name: str, kind: str, documents: Iterable[Mapping[str, object]]
    ) -> str:
        path = self.prefix + name
        hasher = hashlib.sha256()
        size = 0
        count = 0
        with self.archive.open(
            zip_info(RunExportError, path), "w", force_zip64=True
        ) as stream:
            for document in documents:
                encoded = self.encode_document(kind, document)
                stream.write(encoded)
                hasher.update(encoded)
                size += len(encoded)
                count += 1
        self.entries.append(
            _Entry(path, kind, f"sha256:{hasher.hexdigest()}", size, count)
        )
        return path

    def _write_journal(self, name: str, stream_id: JournalStreamId, stop: int) -> str:
        """Write one journal; return its chain digest at `stop`."""
        path = self.prefix + name
        entry_hasher = hashlib.sha256()
        chain_head = chain_start(stream_id.value).value
        size = 0
        sequence = 1
        tally = self._tallies[stream_id.value] = PayloadTally(self.exporter.owned)
        with self.archive.open(
            zip_info(RunExportError, path), "w", force_zip64=True
        ) as target:
            while sequence <= stop:
                page_stop = min(stop, sequence + _JOURNAL_PAGE - 1)
                records = self.storage.journal.read(
                    stream_id, start_sequence=sequence, stop_sequence=page_stop
                )
                if len(records) != page_stop - sequence + 1:
                    raise RunExportError("journal contains a sequence gap")
                for record in records:
                    if record.sequence != sequence:
                        raise RunExportError("journal sequence is not contiguous")
                    encoded = self.encode_journal_record(record)
                    target.write(encoded)
                    entry_hasher.update(encoded)
                    size += len(encoded)
                    chain_head = chain_step(chain_head, record).value
                    tally.add(record.record_type, record.payload, record.sequence)
                    sequence += 1
        # The exported records must reproduce the store's indexed chain head.
        indexed = indexed_cut(self.storage, stream_id, stop)
        if indexed is None or indexed.value != chain_head:
            raise RunExportError("journal differs from its indexed chain digest")
        self.entries.append(
            _Entry(
                path,
                "journal_record",
                f"sha256:{entry_hasher.hexdigest()}",
                size,
                stop,
            )
        )
        return chain_head

    def _lock_documents(
        self, metadata: tuple[object, ...]
    ) -> tuple[dict[str, object], ...]:
        """Locks the run and attempt records own, by role."""
        from awere.export.roles import metadata_roots

        documents: dict[str, dict[str, object]] = {}
        for record in metadata:
            kind = getattr(record, "kind").value
            for role, cited_object in metadata_roots(
                kind, getattr(record, "payload"), RunExportError
            ):
                if role != "lock":
                    continue
                if cited_object.size is None or cited_object.size > STRUCTURAL_LIMIT:
                    raise RunExportError(
                        "run lock exceeds the bounded structural limit"
                    )
                data = self.storage.objects.get_document(cited_object)
                projection, facts = lock_projection(data, cited_object.media_type)
                lock_schema_digests(data, self.schema_digests)
                self._lock_facts[cited_object.locator] = facts
                documents[cited_object.locator] = {
                    "object": cited_object_document(cited_object),
                    **projection,
                }
        return tuple(documents[key] for key in sorted(documents))


def holds_host_log(storage: LocalStorage) -> bool:
    """Whether the exported journal contains a stored host log (S5 5.12)."""
    return any(
        has_host_log(record.payload)
        for record in storage.journal.records_of_type(FAILURE)
    )
