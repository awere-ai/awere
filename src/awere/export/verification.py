"""Run export verification (S7 7.4.4, S7A 7A.2).

Every member, record and cross-reference is verified before any evidence is
returned. Objects are verified by role: the owned closure derived from the
verified records must equal the embedded object table, role for role.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat
import time
import zipfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import cast

from awere.attempt.payloads import check_payload
from awere.base.canonical import canonical_bytes, require_canonical_json
from awere.base.versions import check_version, version_error
from awere.base.viewfiles import ViewFile
from awere.export.completeness import (
    LockFacts,
    PayloadTally,
    RunFacts,
    completeness_of,
    verify_lock_objects,
)
from awere.export.container import (
    OBJECT_SEGMENTS,
    RUN_LISTS,
    RUN_PREFIX,
    SCHEMAS_PREFIX,
    STRUCTURAL_LIMIT,
    ObjectIndex,
    embedded_object,
    exact_object,
    object_path,
    open_members,
    read_segments,
    require_integer,
    require_mapping,
    require_sequence,
    require_text,
    safe_member,
    structural_member,
    validated_members,
    verify_schemas,
)
from awere.export.documents import (
    journal_record_document,
    metadata_document,
)
from awere.export.entry_objects import ExportObjects, member_reader
from awere.export.protection import verify_protection
from awere.export.references import check_origin_shape, check_run_references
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
from awere.export.sealing import Envelope, Members
from awere.export.views import check_view_member, view_files_of, view_rows
from awere.storage.core.codec import decode_mapping, parse_cited_object
from awere.storage.objects.store import OBJECT_SCHEME
from awere.storage.record_roles import Reader, require_journal, require_version
from awere.storage.repositories.history_index import chain_start, chain_step
from awere.values.common import (
    CitedObjectReference,
    FrozenMap,
    Sha256Digest,
)
from awere.values.errors import (
    ObjectIntegrityError,
    ObjectNotFoundError,
    StorageError,
)
from awere.values.keys import ExportKey
from awere.values.storage import (
    RUN_METADATA_VERSION,
    AttemptId,
    JournalRecord,
    JournalStreamId,
    JournalStreamSummary,
    MetadataKind,
    MetadataRecord,
    ObjectReader,
    RunId,
)

_CONTENT_FIELDS = {
    "run",
    "objects",
    "external_objects",
    "schemas",
    "protect_data",
    "project_protect_data",
    "protection",
    "tags",
    "completeness",
    "counts",
    "warnings",
}
_RUN_FIELDS = {
    "run_id",
    "lock_digest",
    "origin",
    "entries",
    "journal_streams",
    "run_locks",
}
_IDENTITIES = {MetadataKind.RUN: RunId, MetadataKind.ATTEMPT: AttemptId}
"""The metadata a contract 1.0 store writes: one run record and its attempts."""


_LOG = logging.getLogger("awere.export.verification")


def inspect_run_export(
    path: Path,
    *,
    expected_content_root: str | None = None,
    key: ExportKey | None = None,
) -> RunExportReport:
    """Verify one run export without opening or mutating a source storage root.

    An encrypted run export needs its master key; without it only the envelope
    and the member structure are checked before the run export is refused.
    """
    with open_verified_run_export(
        path, expected_content_root=expected_content_root, key=key
    ) as verified:
        return verified.report


class VerifiedRunExport:
    """One verified run export retained on its original open file description."""

    def __init__(
        self,
        path: Path,
        expected_content_root: str | None,
        key: ExportKey | None = None,
    ) -> None:
        if not isinstance(path, Path):
            raise TypeError("run export path must be pathlib.Path")
        self._file = None
        self._physical = None
        self._archive = None
        self._closed = False
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
            )
        except OSError as error:
            raise RunExportError(
                "run export must be one regular non-symlink file"
            ) from error
        opened = None
        archive = None
        try:
            opened = os.fdopen(descriptor, "rb")
            state = os.fstat(opened.fileno())
            if not stat.S_ISREG(state.st_mode):
                raise RunExportError("run export must be one regular non-symlink file")
            try:
                archive = zipfile.ZipFile(opened, "r")
            except (UnicodeError, zipfile.BadZipFile, EOFError) as error:
                raise RunExportError("run export is truncated or malformed") from error
            report, content, members, infos, index = _verify_open_export(
                archive, expected_content_root, key
            )
        except BaseException:
            if archive is not None:
                archive.close()
            if opened is not None:
                opened.close()
            else:
                os.close(descriptor)
            raise
        self._file = opened
        self._physical = archive
        self._archive = members
        self._state = (
            state.st_dev,
            state.st_ino,
            state.st_size,
            state.st_mtime_ns,
            state.st_ctime_ns,
            state.st_nlink,
        )
        self.report = report
        self.content = content
        self.infos = infos
        # Verification already established the immutable unique object identities
        # in a scratch index: a read looks up one row, never rescans the table.
        self._objects_by_digest = index

    def __enter__(self) -> VerifiedRunExport:
        self._require_open()
        return self

    def __exit__(self, *unused: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        archive = self._physical
        opened = self._file
        self._physical = None
        self._archive = None
        self._file = None
        index = getattr(self, "_objects_by_digest", None)
        if index is not None:
            index.close()
        if archive is not None:
            archive.close()
        if opened is not None:
            opened.close()

    def _require_open(self) -> Members:
        if self._closed or self._archive is None or self._file is None:
            raise RunExportError("verified portable evidence owner is closed")
        current = os.fstat(self._file.fileno())
        state = (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
            current.st_ctime_ns,
            current.st_nlink,
        )
        if state[:4] != self._state[:4] or (
            state[4] != self._state[4] and state[5] >= self._state[5]
        ):
            raise RunExportError("run export changed after it was verified")
        return self._archive

    def view_files(self) -> list[ViewFile]:
        """The view files the export lists (S8 8.2): none without an inventory."""
        return view_files_of(
            self._require_open(), self.infos, self.content.get("views")
        )

    def schema_documents(self) -> list[tuple[str, bytes]]:
        """The verified schemas the export carries: `(<id>/<major>.<minor>.json, bytes)`."""
        archive = self._require_open()
        return [
            (
                cast(str, value["path"]).removeprefix(SCHEMAS_PREFIX),
                structural_member(archive, self.infos[cast(str, value["path"])]),
            )
            for value in cast(list[dict[str, object]], self.content["schemas"])
        ]

    def run_document(self) -> dict[str, object]:
        """The verified run document: a run export holds one run."""
        self._require_open()
        return require_mapping(self.content["run"], "run")

    def run_list(
        self, run: Mapping[str, object], key: str
    ) -> Iterator[dict[str, object]]:
        """Stream one growing list of a verified run from its manifest segments."""
        archive = self._require_open()
        return read_segments(
            archive,
            self.infos,
            run[key],
            f"{RUN_PREFIX}manifest/{RUN_LISTS[key]}/",
            key.replace("_", " "),
        )

    def iter_records(
        self, kind: str | None, stream_id: str | None
    ) -> Iterator[tuple[str, str | None, int, str, dict[str, object]]]:
        archive = self._require_open()
        for (
            path,
            entry_kind,
            entry_stream,
            entry_digest,
        ) in self._record_sources():
            if kind is not None and entry_kind != kind:
                continue
            if stream_id is not None and entry_stream != stream_id:
                continue
            info = self.infos[path]
            ordinal = 0
            with archive.open(info, "r") as source:
                while True:
                    line = source.readline(STRUCTURAL_LIMIT + 1)
                    if not line:
                        break
                    if len(line) > STRUCTURAL_LIMIT or not line.endswith(b"\n"):
                        raise RunExportError(
                            "portable evidence record is oversized or truncated"
                        )
                    value = require_canonical_json(line[:-1])
                    document = require_mapping(value, "portable evidence record")
                    ordinal += 1
                    yield (
                        entry_kind,
                        entry_stream,
                        ordinal,
                        entry_digest,
                        document,
                    )

    def object_documents(self) -> Iterator[dict[str, object]]:
        archive = self._require_open()
        yield from read_segments(
            archive,
            self.infos,
            self.content["objects"],
            OBJECT_SEGMENTS,
            "objects",
        )

    def object_document(self, digest: str) -> dict[str, object] | None:
        """Find verified metadata without rescanning the complete manifest."""
        self._require_open()
        return self._objects_by_digest.get(digest)

    def read_object(self, digest: str, max_bytes: int) -> bytes:
        archive = self._require_open()
        if type(max_bytes) is not int or max_bytes < 0:
            raise RunExportError("object byte limit must be nonnegative")
        document = self._objects_by_digest.get(digest)
        if document is None:
            raise RunExportError("embedded object is absent from the export")
        size = require_integer(document["size"], "object byte size")
        if size > max_bytes:
            raise RunExportError("embedded object exceeds the requested byte limit")
        info = self.infos[require_text(document["path"], "object path")]
        try:
            with archive.open(info, "r") as source:
                data = source.read(size + 1)
        except MemoryError as error:
            raise RunExportError(
                "reading an embedded object ran out of memory; read it where more "
                "memory is available, or stream it with `awere read object --out`"
            ) from error
        if len(data) != size or len(data) > max_bytes:
            raise RunExportError("embedded object size differs during reading")
        if Sha256Digest.from_bytes(data).value != digest:
            raise RunExportError("embedded object digest differs during reading")
        return data

    def open_object(self, digest: str) -> ObjectReader:
        """A streaming reader of one embedded object; its chunks are verified
        against the digest and size after the last one."""
        self._require_open()
        document = self._objects_by_digest.get(digest)
        if document is None:
            raise RunExportError("embedded object is absent from the export")
        size = require_integer(document["size"], "object byte size")
        info = self.infos[require_text(document["path"], "object path")]
        if info.file_size != size:
            raise RunExportError("embedded object size differs during reading")
        return member_reader(
            self._require_open(),
            info,
            CitedObjectReference(OBJECT_SCHEME, digest, digest=digest, size=size),
        )

    def _record_sources(
        self,
    ) -> tuple[tuple[str, str, str | None, str], ...]:
        sources: list[tuple[str, str, str | None, str]] = []
        run = self.run_document()
        stream_by_path: dict[str, str] = {}
        for raw in self.run_list(run, "journal_streams"):
            stream = require_mapping(raw, "journal stream")
            stream_by_path[require_text(stream["path"], "journal path")] = require_text(
                stream["stream_id"], "journal stream identity"
            )
        for raw in self.run_list(run, "entries"):
            entry = require_mapping(raw, "entry")
            path = require_text(entry["path"], "entry path")
            sources.append(
                (
                    path,
                    require_text(entry["kind"], "entry kind"),
                    stream_by_path.get(path),
                    require_text(entry["digest"], "entry digest"),
                )
            )
        return tuple(sorted(sources, key=lambda item: (item[0], item[1], item[3])))


def open_verified_run_export(
    path: Path,
    *,
    expected_content_root: str | None = None,
    key: ExportKey | None = None,
) -> VerifiedRunExport:
    try:
        return VerifiedRunExport(path, expected_content_root, key)
    except MemoryError as error:
        raise RunExportError(
            "run export verification ran out of memory; no verification "
            "result was produced (the run export was not judged); verify it where "
            "more memory is available"
        ) from error
    except RecursionError as error:
        raise RunExportError(
            "run export verification stopped: a record is nested too deeply"
        ) from error
    except (OSError, sqlite3.Error) as error:
        raise RunExportError(
            "run export verification failed on a resource error (disk, "
            "scratch space or file system); no verification result was "
            f"produced: {error}"
        ) from error


def _verify_open_export(
    physical: zipfile.ZipFile,
    expected_content_root: str | None,
    key: ExportKey | None,
) -> tuple[
    RunExportReport,
    dict[str, object],
    Members,
    Mapping[str, zipfile.ZipInfo],
    ObjectIndex,
]:
    started = time.monotonic()
    _LOG.info("verifying run export: %d members", len(physical.NameToInfo))
    try:
        expected = (
            Sha256Digest(expected_content_root).value
            if expected_content_root is not None
            else None
        )
    except (TypeError, ValueError) as error:
        raise RunExportError(
            "expected content root must be a canonical SHA-256 identity"
        ) from error
    try:
        validated = validated_members(RunExportError, physical)
        archive, infos, envelope = open_members(
            physical,
            validated,
            key,
            (RUN_EXPORT_FORMAT, RUN_EXPORT_VERSION),
            "run export",
        )
        root_info = infos.get(RUN_EXPORT_ROOT)
        if root_info is None and "manifest.json" in infos:
            header = require_canonical_json(
                structural_member(archive, infos["manifest.json"])
            )
            check_version(
                header,
                RUN_EXPORT_FORMAT,
                RunExportError,
                highest=RUN_EXPORT_VERSION,
            )
        if root_info is None and "checkpoint-file.json" in infos:
            raise RunExportError(
                "the file is a checkpoint file (awere.checkpoint-file), not an "
                f"run export ({RUN_EXPORT_FORMAT}); its format is unsupported here"
            )
        if root_info is None or root_info.file_size > STRUCTURAL_LIMIT:
            raise RunExportError("run export root manifest is absent or large")
        decoded = require_canonical_json(structural_member(archive, root_info))
        check_version(
            decoded,
            RUN_EXPORT_FORMAT,
            RunExportError,
            highest=RUN_EXPORT_VERSION,
        )
        root = exact_object(
            decoded,
            {"format", "version", "creation", "content", "content_root"},
            "run export root",
        )
        if root["format"] != RUN_EXPORT_FORMAT:
            raise RunExportError("run export format is unsupported")
        version = root["version"]
        if type(version) is not int or version != RUN_EXPORT_VERSION:
            raise version_error(RUN_EXPORT_FORMAT, version, RunExportError)
        creation = exact_object(
            root["creation"],
            {"created_at_unix_ns", "producer", "producer_version"},
            "run export creation metadata",
        )
        created = require_integer(creation["created_at_unix_ns"], "creation time")
        if (
            created < 0
            or creation["producer"] != "awere"
            or not isinstance(creation["producer_version"], str)
            or not creation["producer_version"]
        ):
            raise RunExportError("run export creation metadata differs")
        content = exact_object(
            root["content"],
            _CONTENT_FIELDS | {"views"},
            "run export content",
        )
        declared_root = require_text(root["content_root"], "content root")
        actual_root = Sha256Digest.from_bytes(canonical_bytes(content)).value
        if declared_root != actual_root:
            raise RunExportError("run export content root differs")
        if expected is not None and expected != actual_root:
            raise RunExportError("run export differs from the expected root")
        index = ObjectIndex(sealed=envelope is not None)
        try:
            _verify_export_content(archive, infos, content, index, envelope)
        except BaseException:
            index.close()
            raise
        _LOG.info(
            "run export verified: %d objects in %.1f s",
            index.count,
            time.monotonic() - started,
        )
        completeness = FrozenMap(
            require_mapping(content["completeness"], "completeness")
        )
        counts = FrozenMap(require_mapping(content["counts"], "counts"))
        warnings_raw = require_sequence(content["warnings"], "warnings")
        warnings = tuple(
            FrozenMap(require_mapping(value, "warning")) for value in warnings_raw
        )
        return (
            RunExportReport(
                actual_root,
                created,
                completeness,
                counts,
                warnings,
                None,
                expected is not None,
                True if expected is not None else None,
                version,
                cast(bool, content["protect_data"]),
                cast(bool, content["project_protect_data"]),
            ),
            content,
            archive,
            infos,
            index,
        )
    except RunExportError:
        raise
    except (zipfile.BadZipFile, EOFError) as error:
        raise RunExportError("run export is truncated or malformed") from error
    except (KeyError, TypeError, ValueError, StorageError) as error:
        raise RunExportError(
            f"run export contains invalid typed evidence: {error}"
        ) from error


def _verify_export_content(
    archive: Members,
    infos: Mapping[str, zipfile.ZipInfo],
    content: dict[str, object],
    index: ObjectIndex,
    envelope: Envelope | None,
) -> None:
    # Members other than objects; objects are counted, their paths are disjoint.
    members = {RUN_EXPORT_ROOT}
    previous = ""
    for raw in read_segments(
        archive,
        infos,
        content["objects"],
        OBJECT_SEGMENTS,
        "objects",
        members,
    ):
        previous, value = embedded_object(archive, infos, raw, previous)
        index.add(previous, value)
    _LOG.info("run export objects verified: %d", index.count)

    run = exact_object(content["run"], _RUN_FIELDS, "run")
    # Closed on every path: a failure must not leave the scratch database open.
    with OwnedObjects(
        ExportObjects(archive),
        RunExportError,
        verify=False,
        sealed=envelope is not None,
    ) as owned:
        warnings: list[dict[str, object]] = []
        required: dict[str, str] = {}
        fact, totals, run_record = _verify_run(
            archive, infos, run, owned, members, RUN_PREFIX, required
        )
        verify_schemas(archive, infos, content["schemas"], required, members)
        _LOG.info("run export run verified")
        if content.get("views") is not None:
            for row in view_rows(archive, infos, content["views"], members):
                check_view_member(archive, infos[cast(str, row["path"])], row)
        facts = [fact]
        run_records = [run_record]
        if (
            not all(name in infos for name in members)
            or len(infos) != len(members) + index.count
        ):
            raise RunExportError("run export membership differs")

        owned_count = 0
        for expected in owned.documents(lambda digest: object_path(digest)):
            owned_count += 1
            declared = index.get(cast(str, expected["digest"]))
            if declared is None or canonical_bytes(expected) != canonical_bytes(
                declared
            ):
                raise RunExportError(
                    "embedded objects differ from the objects owned by role"
                )
    if owned_count != index.count:
        raise RunExportError("embedded objects differ from the objects owned by role")
    external = [dict(value.items()) for value in owned.external_documents()]
    declared_external = require_sequence(
        content["external_objects"], "external artifacts"
    )
    if canonical_bytes(declared_external) != canonical_bytes(external):
        raise RunExportError("external object citations differ from the role fields")
    for value in external:
        if parse_cited_object(value).scheme == OBJECT_SCHEME:
            raise RunExportError("embedded object is listed as external")
    warnings.extend(
        {
            "kind": "external_object_reference",
            "object": value,
            "availability": "not_embedded",
        }
        for value in external
    )
    declared_warnings = require_sequence(content["warnings"], "warnings")
    if [canonical_bytes(value) for value in declared_warnings] != sorted(
        canonical_bytes(value) for value in warnings
    ):
        raise RunExportError("run export warning classification differs")
    completeness = completeness_of(tuple(facts), bool(external))
    if canonical_bytes(content["completeness"]) != canonical_bytes(completeness):
        raise RunExportError("run export completeness classification differs")
    counts = {
        **totals,
        "embedded_objects": index.count,
        "external_objects": len(external),
    }
    if canonical_bytes(content["counts"]) != canonical_bytes(counts):
        raise RunExportError("run export evidence counts differ")
    from awere.export.protection import recorded_protection

    project_protect_data = content["project_protect_data"]
    if type(project_protect_data) is not bool:
        raise RunExportError("run export project_protect_data is not Boolean")
    (run_record,) = run_records
    protect_data = (
        recorded_protection(RunExportError, run_record) or project_protect_data
    )
    if content["protect_data"] is not protect_data:
        raise RunExportError("run export protect_data differs from its run and project")
    verify_protection(
        RunExportError,
        protect_data,
        content["protection"],
        content["tags"],
        envelope,
        host_log=any(
            tally.host_logs for fact in facts for tally in fact.tallies.values()
        ),
    )


def _verify_run(
    archive: Members,
    infos: Mapping[str, zipfile.ZipInfo],
    run: dict[str, object],
    owned: OwnedObjects,
    members: set[str],
    prefix: str,
    schemas: dict[str, str] | None = None,
) -> tuple[RunFacts, dict[str, int], dict[str, object]]:
    """Verify one run; return its facts, counts and run record payload.

    The run's growing lists are read from their manifest segments. They hold one
    record per attempt stream or lock, never one per journal record.
    """
    run = {
        **run,
        **{
            key: list(
                read_segments(
                    archive,
                    infos,
                    run[key],
                    f"{prefix}manifest/{directory}/",
                    key.replace("_", " "),
                    members,
                )
            )
            for key, directory in RUN_LISTS.items()
        },
    }
    run_id = cast(str, run["run_id"])
    entries: dict[str, dict[str, object]] = {}
    for raw in require_sequence(run["entries"], "entries"):
        entry = exact_object(
            raw,
            {"path", "kind", "digest", "size", "record_count"},
            "entry",
        )
        member_path = safe_member(
            RunExportError, require_text(entry["path"], "entry path")
        )
        if member_path in entries or member_path in members:
            raise RunExportError("run export entry path is duplicated")
        entries[member_path] = entry
    members.update(entries)
    if [path for path in entries] != sorted(entries):
        raise RunExportError("run entries are not in path order")

    stream_by_path: dict[str, dict[str, object]] = {}
    journal_stream_ids: list[str] = []
    journal_cuts: dict[str, int] = {}
    for raw in require_sequence(run["journal_streams"], "journal streams"):
        stream = exact_object(
            raw,
            {
                "stream_id",
                "path",
                "record_count",
                "journal_digest",
            },
            "journal stream",
        )
        stream_path = safe_member(
            RunExportError, require_text(stream["path"], "journal path")
        )
        if stream_path != f"{prefix}journals/{len(stream_by_path) + 1:06d}.jsonl":
            raise RunExportError("journal path differs from its stream ordinal")
        stream_id = JournalStreamId(
            require_text(stream["stream_id"], "journal stream identity")
        )
        record_count = require_integer(stream["record_count"], "journal record count")
        JournalStreamSummary(stream_id, record_count, record_count)
        Sha256Digest(require_text(stream["journal_digest"], "journal digest"))
        journal_stream_ids.append(stream_id.value)
        journal_cuts[stream_id.value] = record_count
        stream_by_path[stream_path] = stream
    if journal_stream_ids != sorted(set(journal_stream_ids)):
        raise RunExportError("journal stream identities are duplicated or unordered")
    if [path for path, entry in entries.items() if entry["kind"] == "metadata"] != [
        f"{prefix}metadata.jsonl"
    ]:
        raise RunExportError("run export metadata path must be run/metadata.jsonl")
    journal_paths = {
        path for path, entry in entries.items() if entry["kind"] == "journal_record"
    }
    if journal_paths != set(stream_by_path):
        raise RunExportError("journal entries differ from the journal streams")

    tallies: dict[str, PayloadTally] = {}
    metadata: list[dict[str, object]] = []
    totals: dict[str, int] = {}
    # One reader for the whole run: a document many checkpoints own is read once.
    read = document_reader(owned.source, check_trees=True)
    for member_path, entry in entries.items():
        info = infos.get(member_path)
        if info is None:
            raise RunExportError("run export membership differs")
        size = require_integer(entry["size"], "entry byte size")
        if size < 0 or info.file_size != size:
            raise RunExportError("run export entry size differs")
        expected = require_text(entry["digest"], "entry digest")
        kind = require_text(entry["kind"], "entry kind")
        if kind == "journal_record":
            stream = stream_by_path[member_path]
            tally = tallies[cast(str, stream["stream_id"])] = PayloadTally(owned)
            actual, actual_count = _verify_journal_entry(
                archive, info, stream, owned, tally, read
            )
        elif kind == "metadata":
            actual, actual_count = _verify_metadata_entry(
                archive, info, owned, metadata, read
            )
        else:
            raise RunExportError("run export evidence kind is unsupported")
        if actual != expected:
            raise RunExportError("run export entry digest differs")
        if require_integer(entry["record_count"], "entry record count") != actual_count:
            raise RunExportError("run export record count differs")
        totals[kind] = totals.get(kind, 0) + actual_count

    lock_facts: dict[str, LockFacts] = verify_lock_objects(archive, infos, run, schemas)
    lock_objects = {
        (
            cast(str, require_mapping(value, "run lock")["content_digest"]),
            cast(
                str,
                require_mapping(
                    require_mapping(value, "run lock")["object"],
                    "lock",
                )["locator"],
            ),
        )
        for value in require_sequence(run["run_locks"], "run locks")
    }

    run_records = [
        value
        for value in metadata
        if value["kind"] == "run" and value["identity"] == run_id
    ]
    if len(run_records) != 1 or sum(value["kind"] == "run" for value in metadata) != 1:
        raise RunExportError("an exported run requires exactly one matching run record")
    record = require_mapping(run_records[0]["payload"], "run record payload")
    run_lock = require_mapping(record.get("lock"), "run record lock")
    if (
        require_text(run["lock_digest"], "run lock digest"),
        run_lock.get("locator"),
    ) not in lock_objects:
        raise RunExportError("exported run lock differs from its run record")
    origin = record.get("origin")
    expected_origin = (
        require_mapping(origin, "run origin") if origin is not None else None
    )
    if canonical_bytes(run["origin"]) != canonical_bytes(expected_origin):
        raise RunExportError("exported run origin differs from its run record")
    if expected_origin is not None:
        check_origin_shape(expected_origin)

    bindings = tuple(
        (cast(str, value["kind"]), cast(str, value["identity"]), value["payload"])
        for value in metadata
    )
    try:
        fact = RunFacts.of(
            run_id,
            bindings,
            journal_cuts,
            tallies,
            lock_facts,
            ExportObjects(archive).get,
        )
    except (KeyError, ValueError, ObjectIntegrityError, ObjectNotFoundError) as exc:
        raise RunExportError(f"a published checkpoint is not readable: {exc}") from exc
    check_run_references(
        fact, expected_origin, lock_objects, ExportObjects(archive).get
    )
    counts = {
        "metadata": totals.get("metadata", 0),
        "journal_streams": len(journal_stream_ids),
        "journal_records": totals.get("journal_record", 0),
    }
    return fact, counts, dict(record)


def _verify_metadata_entry(
    archive: Members,
    info: zipfile.ZipInfo,
    owned: OwnedObjects,
    collected: list[dict[str, object]],
    read: Reader,
) -> tuple[str, int]:
    """Verify the run's metadata records; return the entry digest and count."""
    hasher = hashlib.sha256()
    count = 0
    with archive.open(info, "r") as stream:
        while True:
            line = stream.readline(STRUCTURAL_LIMIT + 1)
            if not line:
                break
            if len(line) > STRUCTURAL_LIMIT or not line.endswith(b"\n"):
                raise RunExportError("portable JSONL record is oversized or truncated")
            raw = require_canonical_json(line[:-1])
            value = raw
            if not isinstance(value, dict):
                raise RunExportError("portable JSONL record must be an object")
            _verify_metadata_document(value)
            owned.add_all(family_roots("metadata", value, RunExportError, read))
            collected.append(value)
            hasher.update(line)
            count += 1
    return f"sha256:{hasher.hexdigest()}", count


def _verify_metadata_document(value: dict[str, object]) -> None:
    record = exact_object(
        value,
        {
            "kind",
            "identity",
            "revision",
            "record_version",
            "created_at_unix_ns",
            "updated_at_unix_ns",
            "payload_digest",
            "payload",
        },
        "metadata evidence",
    )
    metadata_kind = MetadataKind(require_text(record["kind"], "metadata kind"))
    identity_type = _IDENTITIES.get(metadata_kind)
    if identity_type is None:
        raise RunExportError(
            f"metadata kind {metadata_kind.value!r} is not one a contract 1.0 store "
            "writes"
        )
    version = RUN_METADATA_VERSION if metadata_kind is MetadataKind.RUN else 1
    found = record["record_version"]
    if type(found) is not int or found != version:
        raise version_error(
            f"awere.{metadata_kind.value}-metadata", found, RunExportError
        )
    parsed = MetadataRecord(
        identity_type(require_text(record["identity"], "metadata identity")),
        metadata_kind,
        require_integer(record["revision"], "metadata revision"),
        require_integer(record["created_at_unix_ns"], "metadata creation time"),
        require_integer(record["updated_at_unix_ns"], "metadata update time"),
        FrozenMap(require_mapping(record["payload"], "metadata payload")),
        found,
    )
    if canonical_bytes(metadata_document(parsed)) != canonical_bytes(record):
        raise RunExportError("metadata payload digest differs")


def _verify_journal_entry(
    archive: Members,
    info: zipfile.ZipInfo,
    stream: dict[str, object],
    owned: OwnedObjects,
    tally: PayloadTally,
    read: Reader,
) -> tuple[str, int]:
    entry_hasher = hashlib.sha256()
    expected_sequence = 1
    stream_id = JournalStreamId(
        require_text(stream["stream_id"], "journal stream identity")
    )
    chain_head = chain_start(stream_id.value).value
    with archive.open(info, "r") as source:
        while True:
            line = source.readline(STRUCTURAL_LIMIT + 1)
            if not line:
                break
            if len(line) > STRUCTURAL_LIMIT or not line.endswith(b"\n"):
                raise RunExportError(
                    "portable journal record is oversized or truncated"
                )
            raw = require_canonical_json(line[:-1])
            value = exact_object(
                raw,
                {
                    "record_version",
                    "stream_id",
                    "sequence",
                    "record_type",
                    "payload",
                    "payload_digest",
                    "created_at_unix_ns",
                },
                "journal record",
            )
            if (
                value["stream_id"] != stream["stream_id"]
                or value["sequence"] != expected_sequence
            ):
                raise RunExportError("portable journal identity or sequence differs")
            kind = require_text(value["record_type"], "journal record type")
            require_journal(kind, RunExportError)
            require_version(kind, value["record_version"], RunExportError)
            payload = value["payload"]
            record = JournalRecord(
                stream_id,
                require_integer(value["sequence"], "journal sequence"),
                kind,
                decode_mapping(canonical_bytes(payload)),
                Sha256Digest(
                    require_text(value["payload_digest"], "journal payload digest")
                ),
                require_integer(value["created_at_unix_ns"], "journal creation time"),
                require_integer(value["record_version"], "journal record version"),
            )
            if canonical_bytes(journal_record_document(record)) != canonical_bytes(
                value
            ):
                raise RunExportError("journal record differs from typed content")
            check_payload(record.record_type, record.record_version, record.payload)
            tally.add(record.record_type, record.payload, record.sequence)
            owned.add_all(
                journal_roots(
                    record.record_type,
                    record.payload,
                    RunExportError,
                    read,
                    version=record.record_version,
                )
            )
            chain_head = chain_step(chain_head, record).value
            entry_hasher.update(line)
            expected_sequence += 1
    count = expected_sequence - 1
    if stream["record_count"] != count or stream["journal_digest"] != chain_head:
        raise RunExportError("portable journal stream summary differs")
    return f"sha256:{entry_hasher.hexdigest()}", count
