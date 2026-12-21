"""Checkpoint files of framework contract 1.0 (S7 7.4.5).

A contract 1.0 checkpoint file (`CHECKPOINT_FILE_FORMAT`) holds one checkpoint
document (`awere.checkpoint`) with its object closure, the lock it was captured
under (`awere.lock`), the origin of its run when that run is derived, and the
digest of the run export it was taken from, if any. It claims no history. The
checkpoint document is stored byte for byte, so its content digest is kept
(S7 7.3.5 rule 2). The objects are exactly those that the `run.checkpoint_published`
record type owns by role, with their structural closure; the verifier derives
the same set and requires it to equal the embedded table.

The layout is a ZIP container whose
`checkpoint-file.json` holds the format, the version, the content and its content
root, whose `objects/sha256-<hex>` members hold the owned objects, and whose
`schemas/<id>/<major>.<minor>.json` members hold the schemas the lock names (but the
built-ins), each the document whose digest the lock records, as a run export carries
them.
"""

from __future__ import annotations

import time
import warnings
import zipfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from awere.base.canonical import (
    JsonValue,
    canonical_bytes,
    parse_json_bytes,
    require_canonical_json,
)
from awere.base.versions import check_version, version_error
from awere.export.container import (
    SCHEMAS_PREFIX,
    STRUCTURAL_LIMIT,
    embedded_object,
    exact_object,
    in_path_order,
    object_compression,
    object_path,
    open_members,
    require_integer,
    require_mapping,
    require_sequence,
    require_text,
    schema_member,
    structural_file,
    structural_member,
    validated_members,
    verify_schemas,
    write_bytes,
    zip_info,
)
from awere.export.entry_objects import ExportObjects
from awere.export.protection import (
    ExportProtection,
    recorded_protection,
    verify_protection,
)
from awere.export.publication import (
    export_parent,
    is_within,
    publish_export,
    remove_temporary,
    staging,
)
from awere.export.references import check_origin_shape
from awere.export.roles import OwnedObjects, document_reader, journal_roots
from awere.export.run_export import RunExportError
from awere.export.sealing import ENVELOPE_PATH, Members, envelope_document
from awere.lock.tags import probe_failure_tags
from awere.storage import LocalStorage
from awere.storage.core.codec import parse_cited_object
from awere.values.common import (
    CitedObjectReference,
    FrozenMap,
    Sha256Digest,
    freeze_portable,
)
from awere.values.keys import ExportKey
from awere.values.storage import (
    RUN_METADATA_VERSION,
    MetadataKind,
    ObjectStore,
    cited_object_document,
)
from awere.version import __version__

CHECKPOINT_FILE_FORMAT = "awere.checkpoint-file"
CHECKPOINT_FILE_VERSION = 1
ROOT_PATH = "checkpoint-file.json"
LOCK_MEDIA = "application/vnd.awere.lock+json"
PUBLISHED = "run.checkpoint_published"

_CONTENT_FIELDS = {
    "checkpoint",
    "lock",
    "origin",
    "source_export_root",
    "protect_data",
    "protection",
    "tags",
    "objects",
    "external_objects",
    "schemas",
}


@dataclass(frozen=True, slots=True)
class MountedCheckpoint:
    """A verified 1.0 checkpoint file: its objects, checkpoint and lock."""

    objects: ObjectStore
    name: str
    checkpoint: CitedObjectReference
    content_digest: str
    lock: CitedObjectReference
    lock_digest: str
    origin: FrozenMap | None
    source_export_root: str | None
    content_root: str
    protect_data: bool = False
    """Effective protection of the checkpoint, inherited by later runs."""
    substitution_checks: Mapping[str, str] = field(default_factory=dict)
    """The check values of the substitution keys of the checkpoint's attempt (S9
    9.8)."""

    containment_tags: tuple[str, ...] = ()
    """Accepted probe-failure tags of the source run, inherited on derive or rerun."""


_JOURNAL_PAGE = 512
"""Journal records read at once when a stream is searched."""


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _lock_digest(objects: ObjectStore, cited_object: CitedObjectReference) -> str:
    from awere.lock.lock import Lock

    return Lock.from_document(
        cast(
            JsonValue,
            _plain(require_canonical_json(objects.get_document(cited_object))),
        )
    ).digest


def _lock_schemas(
    objects: ObjectStore, cited_object: CitedObjectReference
) -> dict[str, str]:
    """The schemas a checkpoint file carries: those its lock names, but the built-ins,
    by `id@major.minor`."""
    from awere.lock.lock import Lock
    from awere.schemas.pool import carried_schemas

    lock = Lock.from_document(
        cast(
            JsonValue,
            _plain(require_canonical_json(objects.get_document(cited_object))),
        )
    )
    return carried_schemas(lock.schemas)


def _schema_entries(
    required: Mapping[str, str],
    documents: Callable[[str], bytes | None],
) -> list[tuple[str, bytes, str]]:
    """`(member path, canonical bytes, digest)` of every schema in `required`, each the
    document whose digest the lock records; `documents` gives the bytes of a relative
    path `<id>/<major>.<minor>.json`, or None."""
    found: list[tuple[str, bytes, str]] = []
    for key, digest in in_path_order(required):
        path = schema_member(key)
        raw = documents(path.removeprefix(SCHEMAS_PREFIX))
        if raw is None:
            raise RunExportError(
                f"the checkpoint's lock names the schema {key}, which its run does not"
                " carry"
            )
        if len(raw) > STRUCTURAL_LIMIT:
            raise RunExportError(
                f"the run's copy of the schema {key} exceeds the bounded limit"
            )
        try:
            data = canonical_bytes(parse_json_bytes(raw))
        except (ValueError, RecursionError) as error:
            raise RunExportError(
                f"the run's copy of the schema {key} cannot be read: {error}"
            ) from None
        if Sha256Digest.from_bytes(data).value != digest:
            raise RunExportError(
                f"the run's copy of the schema {key} is not the document its lock"
                " records"
            )
        found.append((path, data, digest))
    return found


def _directory_documents(directory: Path) -> Callable[[str], bytes | None]:
    def read(relative: str) -> bytes | None:
        try:
            return structural_file(directory / relative)
        except OSError:
            return None

    return read


def _owned(
    objects: ObjectStore,
    checkpoint: CitedObjectReference,
    lock: CitedObjectReference,
    *,
    verify: bool,
    sealed: bool = False,
    check_trees: bool = False,
) -> OwnedObjects:
    owned = OwnedObjects(objects, RunExportError, verify=verify, sealed=sealed)
    try:
        from awere.storage.record_roles import metadata_roots

        read = document_reader(objects, check_trees=check_trees)
        owned.add_all(
            metadata_roots(
                "run",
                {"lock": cited_object_document(lock)},
                RunExportError,
                read,
            )
        )
        owned.add_all(
            journal_roots(
                PUBLISHED,
                {"checkpoint": cited_object_document(checkpoint)},
                RunExportError,
                read,
            )
        )
    except BaseException:
        owned.close()
        raise
    return owned


def _origin_external(owned: OwnedObjects, origin: object) -> None:
    if origin is not None:
        record = check_origin_shape(origin)
        reference = record["source_checkpoint_object"]
        owned.external[canonical_bytes(reference)] = reference


def _find(storage: LocalStorage, name: str) -> CitedObjectReference:
    """A checkpoint of the store by name or content digest, the starting
    checkpoint of a derived run (which no journal publishes) included."""
    for summary in storage.journal.list_streams():
        # In pages: a journal is not held whole.
        for first in range(1, summary.last_sequence + 1, _JOURNAL_PAGE):
            for record in storage.journal.read(
                summary.stream_id,
                start_sequence=first,
                stop_sequence=min(first + _JOURNAL_PAGE - 1, summary.last_sequence),
            ):
                if record.record_type != PUBLISHED:
                    continue
                payload = cast(Mapping[str, object], record.payload)
                if name in (payload["name"], payload["content_digest"]):
                    return parse_cited_object(_plain(payload["checkpoint"]))
    for metadata in storage.metadata.list():
        if metadata.kind is not MetadataKind.ATTEMPT:
            continue
        start = cast(Mapping[str, object], _plain(metadata.payload)).get("start")
        if (
            isinstance(start, Mapping)
            and start.get("kind") == "derived"
            and name in (start.get("name"), start.get("content_digest"))
        ):
            return parse_cited_object(start["checkpoint"])
    raise RunExportError(f"the working store has no 1.0 checkpoint {name!r}")


def create_checkpoint_file(
    source: Path,
    name: str,
    output: Path,
    *,
    protection: ExportProtection = ExportProtection(),
    project_protect_data: bool = False,
) -> MountedCheckpoint:
    """Export one contract 1.0 checkpoint of a working store as a checkpoint file.

    The file holds the checkpoint document byte for byte (its content digest is
    kept), its object closure selected by role, the lock it was captured under
    and the run's origin (S7 7.4.5). `name` is the store-local name or the
    content digest of the checkpoint.
    """
    if output.exists() or output.is_symlink():
        raise RunExportError("checkpoint file output already exists")
    source_path = source.resolve(strict=True)
    output_parent = export_parent(RunExportError, output)
    final_output = (output_parent / output.name).resolve(strict=False)
    if is_within(final_output, source_path):
        raise RunExportError("checkpoint file output must be outside the source root")
    workspace = staging(output_parent)
    temporary = Path(workspace.name) / "checkpoint.partial"
    try:
        with (
            LocalStorage(source_path, read_only=True) as storage,
            storage.read_snapshot(),
        ):
            objects = storage.objects
            checkpoint = _find(storage, name)
            document = cast(
                Mapping[str, object],
                _plain(require_canonical_json(objects.get_document(checkpoint))),
            )
            lock = None
            origin: object = None
            protect_data: bool | None = None
            checks: Mapping[str, str] = {}
            containment_tags: tuple[str, ...] = ()
            for record in storage.metadata.list():
                payload = cast(Mapping[str, object], _plain(record.payload))
                if (
                    record.kind is MetadataKind.ATTEMPT
                    and record.identity.value == document["attempt_id"]
                ):
                    checks = cast(
                        Mapping[str, str], payload.get("substitution_checks", {})
                    )
                if record.kind is MetadataKind.RUN:
                    if record.record_version != RUN_METADATA_VERSION:
                        raise version_error(
                            "awere.run-metadata", record.record_version, RunExportError
                        )
                    if protect_data is not None:
                        raise RunExportError("invalid run metadata for the checkpoint")
                    containment_tags = probe_failure_tags(
                        cast(list[str], payload.get("tags", []))
                    )
                    raw = payload.get("origin")
                    origin = None if raw is None else cast(Mapping[str, object], raw)
                    protect_data = recorded_protection(RunExportError, payload)
                reference = payload.get("lock")
                if reference is None or record.kind not in (
                    MetadataKind.RUN,
                    MetadataKind.ATTEMPT,
                ):
                    continue
                cited_object = parse_cited_object(reference)
                if (
                    cited_object.media_type == LOCK_MEDIA
                    and _lock_digest(objects, cited_object) == document["lock_digest"]
                ):
                    lock = cited_object
            if protect_data is None:
                raise RunExportError("the checkpoint has no run protection record")
            if lock is None:
                raise RunExportError(
                    "the checkpoint's lock is not in the working store"
                )
            mounted = _write(
                objects,
                cast(str, document["name"]),
                checkpoint,
                lock,
                cast(str, document["lock_digest"]),
                cast(
                    FrozenMap | None,
                    None if origin is None else freeze_portable(origin),
                ),
                protect_data or project_protect_data,
                protection,
                temporary,
                # Exported from a store, a checkpoint was cut from no archive: a
                # derived start is the derived run's own, which no source archive
                # holds; the origin still names the source's archive.
                None,
                # The run directory's copies of its schemas, beside the store.
                _directory_documents(source_path.parent / "schemas"),
                checks,
                containment_tags,
            )
        publish_export(RunExportError, temporary, final_output, output_parent)
        return mounted
    except BaseException:
        remove_temporary(RunExportError, temporary)
        raise
    finally:
        workspace.cleanup()


def _write(
    objects: ObjectStore,
    name: str,
    checkpoint: CitedObjectReference,
    lock: CitedObjectReference,
    lock_digest: str,
    origin: FrozenMap | None,
    protect_data: bool,
    protection: ExportProtection,
    temporary: Path,
    source_export_root: str | None,
    schema_documents: Callable[[str], bytes | None],
    substitution_checks: Mapping[str, str],
    containment_tags: tuple[str, ...] = (),
) -> MountedCheckpoint:
    document, tags, warning, seal = protection.apply(
        RunExportError, protect_data, "checkpoint file"
    )
    with _owned(
        objects, checkpoint, lock, verify=True, sealed=seal is not None
    ) as owned:
        _origin_external(owned, origin)
        table = tuple(owned.documents(lambda digest: object_path(digest)))
        external = owned.external_documents()
    schemas = _schema_entries(_lock_schemas(objects, lock), schema_documents)
    content = {
        **({"containment_tags": containment_tags} if containment_tags else {}),
        "substitution_checks": dict(sorted(substitution_checks.items())),
        "checkpoint": {
            "name": name,
            "object": cited_object_document(checkpoint),
            "content_digest": checkpoint.digest,
        },
        "lock": {"object": cited_object_document(lock), "content_digest": lock_digest},
        "origin": origin,
        "source_export_root": source_export_root,
        "protect_data": protect_data,
        "protection": document,
        "tags": tags,
        "objects": table,
        "external_objects": external,
        "schemas": [
            {"path": path, "digest": digest, "size": len(data)}
            for path, data, digest in schemas
        ],
    }
    content_root = Sha256Digest.from_bytes(canonical_bytes(content)).value
    with zipfile.ZipFile(
        temporary, "w", compression=zipfile.ZIP_STORED, allowZip64=True
    ) as physical:
        archive: Members = physical
        if seal is not None:
            write_bytes(
                physical,
                ENVELOPE_PATH,
                envelope_document(
                    CHECKPOINT_FILE_FORMAT,
                    CHECKPOINT_FILE_VERSION,
                    protect_data,
                    tags,
                    document,
                ),
            )
            archive = seal.writer(physical)
        write_bytes(
            archive,
            ROOT_PATH,
            canonical_bytes(
                {
                    "format": CHECKPOINT_FILE_FORMAT,
                    "version": CHECKPOINT_FILE_VERSION,
                    "creation": {
                        "created_at_unix_ns": time.time_ns(),
                        "producer": "awere",
                        "producer_version": __version__,
                    },
                    "content": content,
                    "content_root": content_root,
                }
            ),
        )
        for value in table:
            digest = cast(str, value["digest"])
            cited_object = CitedObjectReference(
                "awere-object",
                digest,
                digest=digest,
                size=cast(int, value["size"]),
            )
            # Streamed page by page and verified after the last chunk.
            with objects.open(cited_object) as reader:
                info = zip_info(
                    RunExportError,
                    cast(str, value["path"]),
                    compression=object_compression(reader.read(0, 65536)),
                )
                with archive.open(info, "w", force_zip64=True) as target:
                    for chunk in reader.chunks():
                        target.write(chunk)
        for path, data, _ in schemas:
            write_bytes(archive, path, data)
    if warning is not None:
        warnings.warn(warning[0], warning[1], stacklevel=4)
    return MountedCheckpoint(
        objects,
        name,
        checkpoint,
        cast(str, checkpoint.digest),
        lock,
        lock_digest,
        origin,
        source_export_root,
        content_root,
        protect_data,
        substitution_checks=dict(substitution_checks),
        containment_tags=containment_tags,
    )


def create_checkpoint_file_from_export(
    objects: ObjectStore,
    checkpoint: CitedObjectReference,
    lock: CitedObjectReference,
    origin: FrozenMap | None,
    protect_data: bool,
    source_export_root: str | None,
    output: Path,
    *,
    schemas: Mapping[str, bytes],
    protection: ExportProtection = ExportProtection(),
    substitution_checks: Mapping[str, str] | None = None,
    containment_tags: tuple[str, ...] = (),
) -> MountedCheckpoint:
    """Export one 1.0 checkpoint of a run export's objects as a checkpoint file.

    `objects` holds the checkpoint's closure and the lock (a run export's objects);
    `origin` comes from the source run record. `protect_data` combines the source
    export's effective data protection and the extracting project's setting.
    `schemas` are the run export's verified schema documents by
    `<id>/<major>.<minor>.json`.
    """
    if output.exists() or output.is_symlink():
        raise RunExportError("checkpoint file output already exists")
    output_parent = export_parent(RunExportError, output)
    final_output = (output_parent / output.name).resolve(strict=False)
    workspace = staging(output_parent)
    temporary = Path(workspace.name) / "checkpoint.partial"
    try:
        document = cast(
            Mapping[str, object],
            _plain(require_canonical_json(objects.get_document(checkpoint))),
        )
        mounted = _write(
            objects,
            cast(str, document["name"]),
            checkpoint,
            lock,
            cast(str, document["lock_digest"]),
            origin,
            protect_data,
            protection,
            temporary,
            source_export_root,
            schemas.get,
            substitution_checks or {},
            containment_tags,
        )
        publish_export(RunExportError, temporary, final_output, output_parent)
        return mounted
    except BaseException:
        remove_temporary(RunExportError, temporary)
        raise
    finally:
        workspace.cleanup()


@contextmanager
def open_checkpoint_file(
    path: Path, key: ExportKey | None = None
) -> Iterator[MountedCheckpoint]:
    """Open and verify a contract 1.0 checkpoint file read-only."""
    try:
        physical = zipfile.ZipFile(path, "r")
    except (OSError, UnicodeError, zipfile.BadZipFile) as error:
        raise RunExportError("checkpoint file cannot be opened") from error
    with physical:
        try:
            mounted = _verify(physical, key)
        except RunExportError:
            raise
        except (KeyError, TypeError, ValueError, zipfile.BadZipFile) as error:
            raise RunExportError(f"checkpoint file is invalid: {error}") from error
        yield mounted


def _verify(physical: zipfile.ZipFile, key: ExportKey | None) -> MountedCheckpoint:
    members = validated_members(RunExportError, physical)
    archive, infos, envelope = open_members(
        physical,
        members,
        key,
        (CHECKPOINT_FILE_FORMAT, CHECKPOINT_FILE_VERSION),
        "checkpoint file",
    )
    root_info = infos.get(ROOT_PATH)
    if root_info is None and "checkpoint.json" in infos:
        header = require_canonical_json(
            structural_member(archive, infos["checkpoint.json"])
        )
        check_version(
            header,
            CHECKPOINT_FILE_FORMAT,
            RunExportError,
            highest=CHECKPOINT_FILE_VERSION,
        )
    if root_info is None or root_info.file_size > STRUCTURAL_LIMIT:
        raise RunExportError("checkpoint file root is absent or large")
    decoded = require_canonical_json(structural_member(archive, root_info))
    check_version(
        decoded,
        CHECKPOINT_FILE_FORMAT,
        RunExportError,
        highest=CHECKPOINT_FILE_VERSION,
    )
    root = exact_object(
        decoded,
        {"format", "version", "creation", "content", "content_root"},
        "checkpoint file root",
    )
    if root["format"] != CHECKPOINT_FILE_FORMAT:
        raise RunExportError("checkpoint file format is unsupported")
    version = root["version"]
    if type(version) is not int or version != CHECKPOINT_FILE_VERSION:
        raise version_error(CHECKPOINT_FILE_FORMAT, version, RunExportError)
    # As the run export's reader and the schema: the producer is `awere` and the version
    # is nonempty text (S7A 7A.1).
    creation = exact_object(
        root["creation"],
        {"created_at_unix_ns", "producer", "producer_version"},
        "checkpoint file creation metadata",
    )
    if (
        require_integer(creation["created_at_unix_ns"], "creation time") < 0
        or creation["producer"] != "awere"
        or not require_text(creation["producer_version"], "creation producer version")
    ):
        raise RunExportError("checkpoint file creation metadata differs")
    raw_content = require_mapping(root["content"], "content")
    content = exact_object(
        raw_content,
        _CONTENT_FIELDS
        | {"substitution_checks"}
        | ({"containment_tags"} if "containment_tags" in raw_content else set()),
        "content",
    )
    content_root = Sha256Digest.from_bytes(canonical_bytes(content)).value
    if root["content_root"] != content_root:
        raise RunExportError("checkpoint file content root differs")
    declared: dict[str, object] = {}
    previous = ""
    for raw in require_sequence(content["objects"], "objects"):
        # As a run export's rows: in digest order without repeats (S7A 7A.2–3).
        previous, value = embedded_object(archive, infos, raw, previous)
        declared[previous] = value
    objects = ExportObjects(archive)
    schema_members: set[str] = set()
    lock_object = parse_cited_object(
        _plain(
            exact_object(content["lock"], {"object", "content_digest"}, "lock")[
                "object"
            ]
        )
    )
    verify_schemas(
        archive,
        infos,
        content["schemas"],
        _lock_schemas(objects, lock_object),
        schema_members,
    )
    if len(infos) != 1 + len(declared) + len(schema_members):
        raise RunExportError("checkpoint file membership differs")
    checkpoint_value = exact_object(
        content["checkpoint"],
        {"name", "object", "content_digest"},
        "checkpoint",
    )
    checkpoint = parse_cited_object(_plain(checkpoint_value["object"]))
    if checkpoint.digest != checkpoint_value["content_digest"]:
        raise RunExportError("checkpoint content digest differs")
    lock_value = exact_object(content["lock"], {"object", "content_digest"}, "lock")
    lock = parse_cited_object(_plain(lock_value["object"]))
    lock_digest = _lock_digest(objects, lock)
    document = cast(
        Mapping[str, object], require_canonical_json(objects.get_document(checkpoint))
    )
    if (
        lock_digest != lock_value["content_digest"]
        or document["lock_digest"] != lock_digest
    ):
        raise RunExportError("checkpoint file lock digest differs")
    if checkpoint_value["name"] != document.get("name"):
        raise RunExportError(
            "checkpoint file name differs from the checkpoint document"
        )
    source = content["source_export_root"]
    if source is not None:
        try:
            Sha256Digest(cast(str, source))
        except (TypeError, ValueError) as exc:
            raise RunExportError(
                "checkpoint file source export root is malformed"
            ) from exc
    if content["origin"] is not None:
        check_origin_shape(content["origin"])
    with _owned(
        objects,
        checkpoint,
        lock,
        verify=False,
        sealed=envelope is not None,
        check_trees=True,
    ) as owned:
        _origin_external(owned, content["origin"])
        expected = {
            cast(str, value["digest"]): value
            for value in owned.documents(lambda digest: object_path(digest))
        }
        external = owned.external_documents()
    if canonical_bytes(expected) != canonical_bytes(declared):
        raise RunExportError("embedded objects differ from the objects owned by role")
    if canonical_bytes(content["external_objects"]) != canonical_bytes(external):
        raise RunExportError("external object citations differ from the role fields")
    verify_protection(
        RunExportError,
        content["protect_data"],
        content["protection"],
        content["tags"],
        envelope,
    )
    inherited_tags = tuple(
        require_text(tag, "containment tag")
        for tag in require_sequence(
            content.get("containment_tags", []), "containment tags"
        )
    )
    if probe_failure_tags(inherited_tags) != inherited_tags:
        raise RunExportError("checkpoint containment tags must name failed probes")
    origin = content["origin"]
    return MountedCheckpoint(
        objects,
        cast(str, checkpoint_value["name"]),
        checkpoint,
        cast(str, checkpoint.digest),
        lock,
        lock_digest,
        cast(FrozenMap, freeze_portable(origin)) if origin is not None else None,
        cast(str | None, content["source_export_root"]),
        content_root,
        cast(bool, content["protect_data"]),
        cast(Mapping[str, str], content.get("substitution_checks", {})),
        inherited_tags,
    )
