"""The experiment export and its load (S7 7.4.9): `export experiment` and `init --from`.

`export_experiment` writes the content of an experiment directory as one file: a run
export of every run of `runs/`, the files of every package of the component pool, every
document of the schema pool, the imported files of `sources/` and the attachments the
exporter names. `load_experiment` creates a new experiment directory from such a file:
its runs are ordinary local runs there (`awere.runs.materialize`), its pools and
sources are the exported ones, and its attachments stay in the export, which AWERE
never unpacks. Loading executes nothing.
"""

from __future__ import annotations

import contextlib
import errno
import shutil
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

import awere.runs as runs
from awere.attempt.store import RunStore, cited_object_from
from awere.base.canonical import (
    JsonValue,
    canonical_bytes,
    require_canonical_json,
)
from awere.base.experiment_layout import STORE, STORE_MARKER
from awere.base.filesystem import remove_tree
from awere.base.refusal import Notice, Refusal, RefusalClass, Refused
from awere.base.refusing import engineering, refuse
from awere.base.schema import Schema, schema_from_value
from awere.directories.sources import pool_entry, walk
from awere.experiment import export_inventory as inventory
from awere.experiment import named, transaction
from awere.experiment.directory import (
    AWERE_DIRECTORY,
    CHECKPOINT_SUFFIX,
    IMPORT_MARKER,
    Entry,
    Experiment,
    publish_awere,
    refuse_root,
    source_name,
)
from awere.experiment.ids import is_run_id
from awere.experiment.index import Index, parse_index, read_index
from awere.experiment.layout import entry_mode
from awere.experiment.pools import _data_digests, held_view
from awere.export.checkpoint_file import CHECKPOINT_FILE_FORMAT, CHECKPOINT_FILE_VERSION
from awere.export.construction import holds_host_log
from awere.export.container import export_zip_size, validated_members
from awere.export.experiment_export import SCHEMAS as SCHEMAS_MEMBER
from awere.export.experiment_export import (
    ExperimentExport,
    ExperimentExportError,
    ExperimentExportTooLarge,
    ExportContent,
    PackageSource,
    attachment_files,
    blob_member,
    write_experiment_export,
)
from awere.export.publication import staging
from awere.export.run_export import (
    RUN_EXPORT_FORMAT,
    RUN_EXPORT_VERSION,
    RunExportError,
)
from awere.export.sealing import ENVELOPE_PATH, Envelope, key_fingerprint, read_envelope
from awere.export_key import export_key
from awere.localrun.component_pool import PoolError
from awere.lock.lock import Lock
from awere.package.inspection import PackageError, package_files
from awere.runs.exporting import protection_required
from awere.runs.history import open_run
from awere.runs.materialize import load_run
from awere.schemas.pool import SchemaPoolError, refusal_class
from awere.values.errors import StorageError, StoreLayoutMissingError


@dataclass(frozen=True, slots=True)
class SchemaItem:
    """One schema of a schema pool: its id, version and digest (`SchemaEntry`)."""

    id: str
    version: str
    digest: str


@dataclass(frozen=True, slots=True)
class ExperimentExported:
    """What `export_experiment` wrote."""

    path: Path
    content_root: str
    runs: tuple[str, ...]
    packages: tuple[str, ...]
    """The package digests of the carried component packages."""
    schemas: tuple[SchemaItem, ...]
    """The carried schemas of the schema pool."""
    sources: tuple[str, ...]
    attachments: tuple[str, ...]
    inventory: Mapping[str, object]
    portability: list[dict[str, object]]
    notices: tuple[Notice, ...]


@dataclass(frozen=True, slots=True)
class ExperimentLoaded:
    """What `load_experiment` created."""

    path: Path
    content_root: str
    name: str | None
    runs: tuple[str, ...]
    packages: tuple[str, ...]
    schemas: tuple[SchemaItem, ...]
    """The schemas placed in the schema pool."""
    sources: tuple[str, ...]
    attachments: tuple[str, ...]
    """The attachments, which stay in the export file."""


def _unreadable(stopped: str, error: Exception) -> Refused:
    if isinstance(error, ExperimentExportTooLarge):
        return Refused(
            Refusal(
                "export_too_large",
                stopped,
                str(error),
                error.fix,
                RefusalClass.ENGINEERING,
            )
        )
    from awere.runs.support import version_refusal

    version = version_refusal(error, stopped)
    if version is not None:
        return version
    return Refused(
        Refusal(
            "experiment_export_unreadable",
            stopped,
            str(error),
            "check the file; it must be an experiment export written by "
            "`awere export experiment`",
            RefusalClass.VALIDITY,
        )
    )


def export_experiment(
    experiment: Experiment,
    out: Path | str,
    *,
    attach: Sequence[Path | str] = (),
    key: str | None = None,
    source_key: str | None = None,
    allow_unencrypted: bool = False,
    data: bool = False,
    complete: bool = False,
    accept_carriers: bool = False,
) -> ExperimentExported:
    """Stage an experiment from a held view and write its version 1 export."""
    destination = Path(out)
    stopped = f"export of the experiment {experiment.path} to {destination}"
    export_key(key)
    export_key(source_key)
    if destination.exists() or destination.is_symlink():
        refuse(
            "output_exists",
            stopped,
            "the file exists already",
            "choose a new file name",
        )
    if not destination.parent.is_dir():
        refuse(
            "output_invalid",
            stopped,
            f"{destination.parent} is not a directory",
            "choose a file in an existing directory",
        )
    try:
        with (
            experiment.lock("shared"),
            staging(destination.parent) as workspace,
        ):
            prepared = _prepare_export(
                experiment,
                Path(workspace),
                stopped,
                attach=attach,
                key=key,
                source_key=source_key if source_key is not None else key,
                allow_unencrypted=allow_unencrypted,
                data=data or complete,
                complete=complete,
                accept_carriers=accept_carriers,
            )
            content, schemas, portability, notices = prepared
            report = write_experiment_export(destination, content)
    except inventory.SchemaConflict as error:
        refuse(
            "schema_conflict",
            stopped,
            str(error),
            "use consistent schema documents",
            RefusalClass.VALIDITY,
        )
    except ExperimentExportTooLarge as error:
        raise _unreadable(stopped, error) from error
    except (ExperimentExportError, OSError) as error:
        refuse("export_failed", stopped, str(error), "fix the cause and export again")
    return ExperimentExported(
        destination,
        report.content_root,
        report.runs,
        report.packages,
        schemas,
        report.sources,
        report.attachments,
        report.inventory,
        portability,
        notices,
    )


def _prepare_export(
    experiment: Experiment,
    workspace: Path,
    stopped: str,
    *,
    attach: Sequence[Path | str],
    key: str | None,
    source_key: str | None,
    allow_unencrypted: bool,
    data: bool,
    complete: bool,
    accept_carriers: bool,
) -> tuple[
    ExportContent, tuple[SchemaItem, ...], list[dict[str, object]], tuple[Notice, ...]
]:
    view = held_view(experiment)
    index = read_index(experiment.root, view)
    try:
        attachments = attachment_files([Path(item) for item in attach])
    except ExperimentExportError as error:
        refuse("attachment_invalid", stopped, str(error), "attach regular files only")
    packages = _packages(experiment, stopped)
    try:
        pooled = experiment.schema_pool.entries()
        schemas = experiment.schema_pool.files()
    except SchemaPoolError as error:
        refuse(error.code, stopped, error.why, error.fix, refusal_class(error.code))
    documents = dict(named.export_files(experiment.root, "run_spec"))
    documents.update(named.export_files(experiment.root, "change_set"))
    for path, body in documents.items():
        inventory.validate_document(path, body)

    descriptor = experiment.descriptor()
    project_protect_data = descriptor.get("protect_data") is True
    evidence = inventory.EvidenceInventory()
    staged = _stage_evidence(
        experiment,
        workspace,
        stopped,
        evidence,
        key,
        source_key,
        allow_unencrypted,
        project_protect_data,
    )
    exported, sources, unread, omitted_runs, starting_unknown, needs_protection = staged
    protect_data = bool(
        project_protect_data
        or evidence.protect_data
        or unread
        or omitted_runs
        or starting_unknown
    )
    available = _data_digests(experiment, view)
    trees = inventory.trees(
        evidence,
        index,
        experiment.data_directory,
        available,
        protect_data=protect_data,
        requested=data,
    )
    schema_items = tuple(
        SchemaItem(item.id, item.version, item.digest) for item in pooled
    )
    schemas_missing = inventory.missing_schemas(
        evidence, {f"{item.id}@{item.version}": item.digest for item in schema_items}
    )
    installed = {p.package_digest for p in packages}
    missing = sorted((evidence.packages | index.package_digests()) - installed)
    images = inventory.images(packages)
    externals = [
        {"origin": origin, "subject": subject, "entry": entry}
        for origin, subject, entry in sorted(evidence.externals)
    ]
    notices = tuple(
        Notice(
            "image_not_fetchable",
            f"image {row['digest']} has no pull reference",
            (row["digest"],),
        )
        for row in images
        if not row["references"]
    ) + tuple(
        Notice(code, f"omitted run {run}: {reason}", (run,))
        for run, code, reason in omitted_runs
    )
    preconditions: list[Refusal] = []
    if needs_protection:
        preconditions.append(
            protection_required(
                stopped,
                "these runs require encrypted run exports: "
                + ", ".join(needs_protection),
            )
        )
    if complete:
        failures = [
            *(f"missing package {digest}" for digest in missing),
            *(
                f"missing schema {row['id']}@{row['version']} ({row['digest']})"
                for row in schemas_missing
            ),
            *(
                f"tree {row['digest']}: {row.get('reason', row['state'])}"
                for row in trees.rows
                if row["state"] != "carried"
            ),
            *(
                f"path source {origin}/{subject}/{entry}"
                for origin, subject, entry in sorted(evidence.externals)
            ),
            *(
                f"image {row['digest']} has no pull reference"
                for row in images
                if not row["references"]
            ),
            *(f"{row['path']}: {row['reason']}" for row in unread),
            *(f"run {run}: {reason}" for run, _, reason in omitted_runs),
            *(
                f"run {run}: starting store has no readable run record"
                for run in starting_unknown
            ),
        ]
        if failures:
            preconditions.append(
                engineering(
                    "export_incomplete",
                    stopped,
                    "\n".join(failures),
                    "make the listed dependencies available and export again",
                )
            )
    if protect_data and not accept_carriers:
        carrier_refusal = _check_carriers(
            stopped, packages, documents, attachments, sources
        )
        if carrier_refusal is not None:
            preconditions.append(carrier_refusal)
    if preconditions:
        fix = preconditions[0].fix
        if len(preconditions) > 1:
            fix = ". ".join(
                item.fix[0].upper() + item.fix[1:] for item in preconditions
            )
        raise Refused(*(replace(item, fix=fix) for item in preconditions))
    content = ExportContent(
        descriptor=descriptor,
        runs=exported,
        packages=packages,
        schemas=schemas,
        sources=sources,
        attachments=attachments,
        inventory={
            "protect_data": protect_data,
            "unread_sources": unread,
            "packages_missing": [{"package_digest": digest} for digest in missing],
            "schemas_missing": schemas_missing,
            "component_names": index.component_rows(),
            "data": trees.rows,
            "images": images,
            "externals": externals,
        },
        trees=trees.documents,
        blobs=trees.blobs,
        documents=documents,
    )
    return (
        content,
        schema_items,
        inventory.portability(documents, index, installed, trees),
        notices,
    )


def _check_carriers(
    stopped: str,
    packages: Sequence[PackageSource],
    documents: Mapping[str, bytes],
    attachments: Sequence[tuple[str, Path]],
    sources: Sequence[Path],
) -> Refusal | None:
    sizes = {
        "package files": [
            (package.directory / name).stat().st_size
            for package in packages
            for name in package.files
        ],
        "named run specs": [
            len(raw) for path, raw in documents.items() if path.startswith("specs/")
        ],
        "named change sets": [
            len(raw) for path, raw in documents.items() if path.startswith("changes/")
        ],
        "plaintext sources": [
            path.stat().st_size for path in sources if _source_envelope(path) is None
        ],
        "attachment files": [path.stat().st_size for _, path in attachments],
    }
    carriers = [
        f"{kind}: {len(values)} files, {sum(values)} bytes"
        for kind, values in sizes.items()
        if values
    ]
    if carriers:
        return engineering(
            "export_carriers_unreviewed",
            stopped,
            "\n".join(carriers),
            "review the plaintext files and pass --accept-carriers",
        )
    return None


class _SourceMismatch(Exception):
    """A source member whose name, run id, or checkpoint digest disagrees with its bytes."""


_UNREADABLE_STORE = {
    "history_unreadable",
    "store_invalid",
    "store_needs_recovery",
    "version_unsupported",
}


def _stage_evidence(
    experiment: Experiment,
    workspace: Path,
    stopped: str,
    evidence: inventory.EvidenceInventory,
    key: str | None,
    source_key: str | None,
    allow_unencrypted: bool,
    project_protect_data: bool,
) -> tuple[
    list[tuple[str, Path, str]],
    list[Path],
    list[dict[str, str]],
    list[tuple[str, str, str]],
    list[str],
    list[str],
]:
    exported: list[tuple[str, Path, str]] = []
    sources: list[Path] = []
    unread: list[dict[str, str]] = []
    omitted_runs: list[tuple[str, str, str]] = []
    starting_unknown: list[str] = []
    needs_protection: list[str] = []
    source_stage = workspace / "sources"
    source_stage.mkdir()
    ready_runs: list[tuple[Entry, Path, str]] = []
    for entry in list(experiment.entries(include_starting=True)):
        role = f"{stopped}, at {entry.place}/{entry.path.name}"
        if entry.place == "sources":
            file = source_stage / entry.path.name
            with entry.path.open("rb") as source, file.open("xb") as copied:
                shutil.copyfileobj(source, copied)
            sources.append(file)
            try:
                _, locks, protected, _ = _evidence(
                    file, source_key, entry.run_id, entry.checkpoint
                )
            except _SourceMismatch as error:
                refuse(
                    "source_identity_mismatch",
                    role,
                    f"source {file.name}: {error}",
                    f"preview with `awere remove source {entry.run_id}`, then repeat with `--confirm` before re-importing",
                    RefusalClass.VALIDITY,
                )
            except _EVIDENCE_ERRORS:
                reason = _key_reason(file, source_key)
                unread.append(
                    {"path": f"sources/{file.name}", "reason": reason or "unreadable"}
                )
            else:
                evidence.add(file.name, locks, protected)
            continue
        database = entry.path / STORE / STORE_MARKER
        file = workspace / f"{entry.run_id}.awere-run"
        try:
            if not database.is_file() or database.stat().st_size == 0:
                if experiment.start_status(entry.path) != "abandoned":
                    starting_unknown.append(entry.run_id)
                continue
            with (
                RunStore(database.parent, read_only=True) as store,
                store.storage.read_snapshot(),
            ):
                attempts = store.attempts()
                try:
                    recorded, payload = store.run()
                except (StorageError, ValueError) as error:
                    if not attempts:
                        if experiment.start_status(entry.path) != "abandoned":
                            starting_unknown.append(entry.run_id)
                        continue
                    omitted_runs.append(
                        (entry.run_id, "experiment_export_unreadable", str(error))
                    )
                    continue
                if recorded != entry.run_id:
                    refuse(
                        "run_renamed",
                        stopped,
                        f"the run directory {entry.run_id} holds run {recorded}",
                        f"rename it back to {recorded}",
                    )
                if not attempts:
                    if experiment.start_status(entry.path) == "live":
                        evidence.protect_data |= cast(bool, payload["protect_data"])
                    continue
                if (
                    key is None
                    and not allow_unencrypted
                    and (
                        project_protect_data
                        or payload["protect_data"]
                        or holds_host_log(store.storage)
                    )
                ):
                    needs_protection.append(f"{entry.place}/{entry.path.name}")
                    evidence.add(
                        entry.run_id,
                        [
                            Lock.from_document(
                                store.get_json(cited_object_from(attempt["lock"]))
                            )
                            for _, attempt in attempts
                        ],
                        cast(bool, payload["protect_data"]),
                    )
                    continue
        except Refused as error:
            if isinstance(error.__cause__, StoreLayoutMissingError):
                if experiment.start_status(entry.path) != "abandoned":
                    starting_unknown.append(entry.run_id)
                continue
            if error.refusal.code in _UNREADABLE_STORE:
                if experiment.start_status(entry.path) == "live":
                    starting_unknown.append(entry.run_id)
                    continue
                omitted_runs.append(
                    (entry.run_id, error.refusal.code, error.refusal.why)
                )
                continue
            raise Refused(replace(error.refusal, stopped=role)) from error
        except (OSError, StorageError, ValueError) as error:
            status = experiment.start_status(entry.path)
            if status == "live":
                starting_unknown.append(entry.run_id)
            elif status != "abandoned":
                omitted_runs.append(
                    (entry.run_id, "experiment_export_unreadable", str(error))
                )
            continue
        ready_runs.append((entry, file, role))
    for entry, file, role in ready_runs:
        try:
            result = _stage_run(
                entry.path, file, key, allow_unencrypted, project_protect_data
            )
        except Refused as error:
            if error.refusal.code == "protection_required":
                # The store may have gained a protected record after preflight.
                needs_protection.append(f"{entry.place}/{entry.path.name}")
                with open_run(entry.path) as history:
                    evidence.add(
                        entry.run_id, history.attempt_locks(), history.protect_data
                    )
                continue
            if error.refusal.code in _UNREADABLE_STORE or (
                error.refusal.code == "export_failed"
                and isinstance(error.__context__, (RunExportError, StorageError))
            ):
                omitted_runs.append(
                    (entry.run_id, error.refusal.code, error.refusal.why)
                )
                continue
            raise Refused(replace(error.refusal, stopped=role)) from error
        except (OSError, StorageError, ValueError) as error:
            raise _unreadable(role, error) from error
        _, locks, protected, _ = _evidence(file, key, entry.run_id)
        evidence.add(entry.run_id, locks, protected)
        exported.append((entry.run_id, file, result.content_root))
    unread.sort(key=lambda row: row["path"])
    return (
        exported,
        sources,
        unread,
        omitted_runs,
        starting_unknown,
        sorted(needs_protection),
    )


_EVIDENCE_ERRORS = (
    Refused,
    OSError,
    StorageError,
    ValueError,
    KeyError,
    TypeError,
    IndexError,
)


def _evidence(
    file: Path, key: str | None, run_id: str, checkpoint: str | None = None
) -> tuple[str | None, list[Lock], bool, bool | None]:
    with open_run(file, key=key) as history:
        expected = "checkpoint_file" if checkpoint is not None else "run_export"
        if history.kind != expected or history.run_id != run_id:
            raise _SourceMismatch(
                f"member holds run {history.run_id} as {history.kind}, expected {expected} of {run_id}"
            )
        if checkpoint is not None:
            checkpoints = history.checkpoints()
            if len(checkpoints) != 1:
                raise _SourceMismatch(
                    f"source {file.name} holds {len(checkpoints)} checkpoints, expected 1"
                )
            actual = checkpoints[0].content_digest
            if actual != checkpoint:
                raise _SourceMismatch(
                    f"source {file.name} holds the checkpoint {actual}, expected {checkpoint}"
                )
        return (
            history.content_root,
            history.attempt_locks() or [history.lock()],
            history.protect_data,
            history.export_project_protection,
        )


def _source_envelope(file: Path) -> Envelope | None:
    checkpoint = file.suffix == CHECKPOINT_SUFFIX
    format_, version = (
        (CHECKPOINT_FILE_FORMAT, CHECKPOINT_FILE_VERSION)
        if checkpoint
        else (RUN_EXPORT_FORMAT, RUN_EXPORT_VERSION)
    )
    try:
        with zipfile.ZipFile(file) as archive:
            infos = validated_members(ExperimentExportError, archive)
            if ENVELOPE_PATH not in infos:
                return None
            return read_envelope(
                archive, infos, format_, version, ExperimentExportError
            )
    except (ValueError, KeyError, TypeError, zipfile.BadZipFile, OSError, EOFError):
        return None


def _key_reason(file: Path, key: str | None) -> str | None:
    """Classify a failed open using the validated envelope's key id."""
    envelope = _source_envelope(file)
    if envelope is None:
        return None
    master = export_key(key)
    if master is None:
        return "key_missing"
    if key_fingerprint(master._material()) != envelope.option["key_id"]:
        return "wrong_key"
    return None


def _stage_run(
    source: Path,
    output: Path,
    key: str | None,
    allow_unencrypted: bool,
    project_protect_data: bool,
) -> runs.Exported:
    database = source / STORE / STORE_MARKER

    def stamp() -> tuple[int, int, int]:
        stat = database.stat()
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    for _ in range(3):
        before = stamp()
        live = database.with_name(database.name + "-shm").exists()
        try:
            result = runs.export(
                source,
                output,
                key=key,
                allow_unencrypted=allow_unencrypted,
                project_protect_data=project_protect_data,
            )
        except Exception:  # noqa: BLE001 - retry only when the stopped database changed
            if live or stamp() == before:
                raise
        else:
            if live or stamp() == before:
                return result
            output.unlink()
        # An immutable SQLite reader cannot pin the main file when a writer starts
        # and checkpoints it. Retry from a newly opened committed prefix.
    refuse(
        "experiment_changed",
        f"exporting {source.name}",
        "the store changed repeatedly while its stopped prefix was read",
        "export again while the run store is stable or has a running writer",
    )


def _packages(experiment: Experiment, stopped: str) -> list[PackageSource]:
    found: list[PackageSource] = []
    for digest in experiment.pool.packages():
        try:
            directory = experiment.pool.verify(digest)
            files = package_files(directory).names
        except (PoolError, PackageError, OSError) as error:
            fix = getattr(error, "fix", "repair the package and export again")
            refuse(
                getattr(error, "code", "package_unreadable"),
                stopped,
                str(error),
                fix,
                RefusalClass.VALIDITY,
            )
        found.append(PackageSource(digest, directory, files))
    return found


def load_experiment(
    archive: Path | str,
    into: Path | str,
    *,
    key: str | None = None,
    source_key: str | None = None,
    expect_root: str | None = None,
    protect_data: bool = False,
    trusted: bool = False,
) -> ExperimentLoaded:
    """Validate an export and publish only the staged .awere directory."""
    source, target = Path(archive), Path(into)
    stopped = f"initializing {target} from {source}"
    export_key(key)
    export_key(source_key)
    created_target = False
    published = False

    def check_target() -> None:
        if target.is_symlink():
            refuse(
                "output_invalid",
                stopped,
                f"{target} is a link",
                "initialize a new directory, or a real empty directory",
            )
        if entry_mode(target) is not None and (
            not target.is_dir() or any(target.iterdir())
        ):
            refuse(
                "experiment_exists",
                stopped,
                f"{target} exists and is not an empty directory",
                "initialize a new directory",
            )

    try:
        check_target()
        with staging(target.parent, loading=True) as tmp:
            workspace = Path(tmp)
            scratch = workspace / "project"
            try:
                with ExperimentExport(source, spool_directory=workspace) as opened:
                    if (
                        expect_root is not None
                        and opened.verified.content_root != expect_root
                    ):
                        refuse_root(stopped, expect_root, opened.verified.content_root)
                    loaded = _build(
                        opened,
                        scratch,
                        workspace / "verified",
                        key,
                        source_key if source_key is not None else key,
                        protect_data,
                    )
                try:
                    target.mkdir()
                except FileExistsError:
                    pass
                else:
                    created_target = True
                if not trusted:
                    (scratch / AWERE_DIRECTORY / IMPORT_MARKER).touch()
                publish_awere(scratch / AWERE_DIRECTORY, target, require_empty=True)
                published = True
                if created_target:
                    transaction._sync(target.parent.resolve())
            finally:
                remove_tree(workspace)
    except ExperimentExportError as error:
        raise _unreadable(stopped, error) from error
    except OSError as error:
        if error.errno == errno.ENAMETOOLONG:
            raise _unreadable(
                stopped,
                ExperimentExportTooLarge(
                    "a path exceeds the filesystem's length limit"
                ),
            ) from error
        if error.errno == errno.EROFS:
            refuse(
                "output_invalid",
                stopped,
                f"the destination or its parent is on a read-only filesystem: {error}",
                "choose a target with a writable parent and destination",
            )
        if error.errno == errno.EXDEV:
            refuse(
                "output_invalid",
                stopped,
                f"the staging directory and destination are on different filesystems: {error}",
                "choose a target on the same filesystem as its parent",
            )
        refuse(
            "output_invalid",
            stopped,
            str(error),
            "check the archive and destination directory permissions and retry",
            RefusalClass.ENGINEERING,
        )
    finally:
        if created_target and not published:
            with contextlib.suppress(OSError):
                target.rmdir()
    return replace(loaded, path=target)


def _verify_evidence(
    opened: ExperimentExport,
    member: str,
    file: Path,
    key: str | None,
    run_id: str,
    *,
    checkpoint: str | None = None,
    content_root: str | None = None,
) -> tuple[list[Lock], bool, bool | None]:
    opened.copy_to(member, file)
    role = f"load of {member} of {opened.path}"
    try:
        size = export_zip_size(file)
    except (OSError, UnicodeError, zipfile.BadZipFile) as error:
        raise _unreadable(role, error) from error
    opened.charge_expanded(size, f"decoded {member} member bytes")
    try:
        root, locks, protected, project_protected = _evidence(
            file, key, run_id, checkpoint
        )
        if content_root is not None and root != content_root:
            raise ExperimentExportError(
                "the run's content root differs from its inventory row"
            )
    except _SourceMismatch as error:
        raise _unreadable(role, error) from error
    except _EVIDENCE_ERRORS as error:
        if _key_reason(file, key) is not None:
            option = (
                "--source-key or --key" if member.startswith("sources/") else "--key"
            )
            refuse(
                "export_key_missing",
                role,
                "this member needs a usable key",
                f"supply {option}",
            )
        cause = ValueError(error.refusal.why) if isinstance(error, Refused) else error
        raise _unreadable(role, cause) from error
    return locks, protected, project_protected


def _load_index(opened: ExperimentExport, scratch: Path) -> Index:
    inventory = opened.verified.inventory
    document = {
        "format": "awere.experiment-index",
        "version": 1,
        "components": inventory["component_names"],
        "data": [
            {
                "digest": row["digest"],
                "names": row.get("names", []),
            }
            for row in inventory["data"]
        ],
    }
    try:
        return parse_index(scratch, canonical_bytes(document))
    except Refused as error:
        raise ExperimentExportError(error.refusal.why) from error


def _build(
    opened: ExperimentExport,
    scratch: Path,
    staging: Path,
    key: str | None,
    source_key: str | None,
    protect_data: bool,
) -> ExperimentLoaded:
    content = opened.verified
    descriptor = content.descriptor
    outer_protected = content.inventory.get("protect_data") is True
    project_protected = descriptor.get("protect_data") is True
    run_ids = {member.run_id for member in content.runs}
    run_stage, source_stage = staging / "runs", staging / "sources"
    staging.mkdir()
    run_stage.mkdir()
    source_stage.mkdir()
    evidence = inventory.EvidenceInventory()
    for member in content.runs:
        if not is_run_id(member.run_id):
            raise ExperimentExportError(f"invalid run id {member.run_id!r}")
        file = run_stage / Path(member.path).name
        locks, protected, exporting_project = _verify_evidence(
            opened,
            member.path,
            file,
            key,
            member.run_id,
            content_root=member.content_root,
        )
        if exporting_project is not project_protected:
            raise ExperimentExportError(
                f"{member.path} project protection differs from the descriptor"
            )
        if protected and not outer_protected:
            raise ExperimentExportError(f"{member.path} requires outer protect_data")
        evidence.add(member.run_id, locks, protected)
    excluded = {row["path"] for row in content.inventory.get("unread_sources", [])}
    full_sources: set[str] = set()
    checkpoint_sources: set[str] = set()
    for name in content.sources:
        parsed = source_name(name)
        member = f"sources/{name}"
        if parsed is None or parsed[0] in run_ids:
            raise ExperimentExportError(
                f"{member} has an invalid name or also occurs as a run"
            )
        run_id, checkpoint = parsed
        if run_id in full_sources or (
            checkpoint is None and run_id in checkpoint_sources
        ):
            raise ExperimentExportError(
                f"{member}: conflicting sources for run {run_id}"
            )
        (full_sources if checkpoint is None else checkpoint_sources).add(run_id)
        locks, protected, exporting_project = _verify_evidence(
            opened,
            member,
            source_stage / name,
            source_key,
            run_id,
            checkpoint=checkpoint,
        )
        if protected and not outer_protected:
            raise ExperimentExportError(f"{member} requires outer protect_data")
        if member not in excluded:
            evidence.add(name, locks, protected)
    schemas = [_read_schema(opened, relative) for relative in content.schemas]
    index = _load_index(opened, scratch)
    evidence.check(
        index,
        {p.package_digest for p in content.packages},
        {f"{s.id}@{s.version}": s.digest for s in schemas},
        content.inventory,
        run_ids | set(content.sources),
    )
    for member in content.documents:
        try:
            inventory.validate_document(member, opened.structural_bytes(member))
        except Refused as error:
            raise _unreadable(
                f"load of {member} of {opened.path}", ValueError(error.refusal.why)
            ) from error

    directory = Experiment.create(
        scratch,
        name=cast(str | None, descriptor.get("name")),
        description=cast(str | None, descriptor.get("description")),
        protect_data=outer_protected or protect_data,
    )
    for package in content.packages:
        package_directory = staging / "package"
        package_directory.mkdir()
        for name in package.files:
            if "/" in name:
                (package_directory / name).parent.mkdir(exist_ok=True)
            opened.copy_to(package.prefix + name, package_directory / name)
        try:
            digest, _, _ = directory.pool.place(package_directory)
        except PoolError as error:
            raise ExperimentExportError(error.why) from error
        finally:
            remove_tree(package_directory)
        if digest != package.package_digest:
            raise ExperimentExportError(
                f"package {package.package_digest} changed when placed"
            )

    try:
        directory.schema_pool.add(schemas, f"loading {opened.path}")
    except SchemaPoolError as error:
        raise ExperimentExportError(error.why) from error
    for name in content.sources:
        file = source_stage / name
        file.chmod(0o444)
        file.rename(directory.sources_directory / name)
    for member in content.runs:
        try:
            loaded = load_run(
                run_stage / Path(member.path).name,
                directory.runs_directory / member.run_id,
                key=key,
            )
        except Refused as error:
            raise _unreadable(
                f"load of {member.path} of {opened.path}", ValueError(error.refusal.why)
            ) from error
        if loaded.run_id != member.run_id or loaded.content_root != member.content_root:
            raise ExperimentExportError(f"{member.path} changed when materialized")
    _materialize_trees(opened, directory.data_directory)
    for kind in sorted({member.split("/", 1)[0] for member in content.documents}):
        (directory.root / kind).mkdir()
    for member in content.documents:
        opened.copy_to(member, directory.root / member)
    (directory.root / "index.json").write_bytes(index.to_bytes())
    return ExperimentLoaded(
        scratch,
        content.content_root,
        cast(str | None, descriptor.get("name")),
        tuple(m.run_id for m in content.runs),
        tuple(p.package_digest for p in content.packages),
        tuple(SchemaItem(s.id, str(s.version), s.digest) for s in schemas),
        content.sources,
        content.attachments,
    )


def _materialize_trees(opened: ExperimentExport, pool: Path) -> None:
    for digest, nodes in opened.verified.nodes.items():
        root = pool_entry(pool, digest)
        root.mkdir()
        for node in nodes:
            target = root / node["path"]
            if node["kind"] == "directory":
                target.mkdir()
            else:
                opened.copy_to(blob_member(node["digest"]), target)
                target.chmod(0o555 if node["executable"] else 0o444)
        if walk(root, check_writable=False) != digest:
            raise ExperimentExportError(
                f"materialized tree {digest} has a different digest"
            )


def _read_schema(opened: ExperimentExport, relative: str) -> Schema:
    member = SCHEMAS_MEMBER + relative
    raw = opened.structural_bytes(member)
    try:
        schema = schema_from_value(cast(JsonValue, require_canonical_json(raw)))
    except ValueError as error:
        raise ExperimentExportError(
            f"{member} is not a schema document: {error}"
        ) from error
    if relative != f"{schema.id}/{schema.version}.json":
        raise ExperimentExportError(f"{member} holds {schema.id} {schema.version}")
    return schema
