"""Exporting runs and collecting garbage: `export` and `gc` (S7 7.4.3, 7.4.8)."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from awere.attempt.checkpoints import Checkpoint, read_state
from awere.attempt.records import CHECKPOINT_PUBLISHED, RecordError
from awere.attempt.store import (
    RunStore,
    StoreBusy,
    cited_object_from,
    older_store_refusal,
)
from awere.base.experiment_layout import RUN_SCHEMAS
from awere.base.lock.reading import DeclarationError
from awere.base.refusal import Refusal, Refused
from awere.base.refusing import refuse, validity
from awere.export.checkpoint_file import (
    create_checkpoint_file,
    create_checkpoint_file_from_export,
)
from awere.export.construction import create_run_export
from awere.export.protection import ExportProtection
from awere.export.run_export import RunExportError
from awere.export_key import export_key
from awere.runs.history import (
    open_export_history,
    open_run,
)
from awere.runs.support import reading, source_kind, store_directory, version_refusal
from awere.schedule.state import STATE_FORMAT
from awere.storage.retention import collect_garbage, owned_digests
from awere.values.common import CitedObjectReference, FrozenMap, freeze_portable
from awere.values.errors import (
    StorageConflictError,
    StorageError,
    StorageRecoveryRequiredError,
    StoreLayoutError,
)


@dataclass(frozen=True, slots=True)
class Exported:
    """What `export` wrote."""

    path: Path
    kind: Literal["run_export", "checkpoint_file"]
    content_root: str
    """The content root (digest) of the new run export or checkpoint file."""
    runs: tuple[str, ...]
    """The runs a run export holds; the source run of a checkpoint file."""
    checkpoint: str | None = None
    """The name of the checkpoint a checkpoint file holds."""


PROTECTION_REQUIRED = ": supply a run export key"
"""Where the protection check of the export (`awere.export.protection`) ends the
description of what is required and begins what to supply."""


def protection_required(stopped: str, why: str) -> Refusal:
    return validity(
        "protection_required",
        stopped,
        why,
        "encrypt the export (`--key ENV`), or accept the weaker unencrypted export with"
        " `--allow-unencrypted`",
    )


def export(
    source: Path | str,
    out: Path | str,
    *,
    checkpoint: str | None = None,
    key: str | None = None,
    source_key: str | None = None,
    allow_unencrypted: bool = False,
    views: bool = False,
    project_protect_data: bool = False,
) -> Exported:
    """Write a run export, or one checkpoint as a checkpoint file (S7 7.4).

    By default `source` (a run directory) becomes a run export at `out`: one run,
    every checkpoint of it and no code. With `views`, the view files of the run
    directory are added as an optional inventory (S8 8.2): outside the closure of
    the run, under the protection the run's data gives the export.

    With `checkpoint` (a checkpoint name or digest), `source` is the source of
    that checkpoint, a run directory **or a run export**, and `out` receives a
    checkpoint file with the checkpoint, its object closure, its lock and the
    origin of its run. A file taken from a run export records the run export's digest
    and uses the export's effective data protection or the extracting project's setting.

    Protected data and stored host logs require protection: `key` (64 hexadecimal digits) encrypts the output;
    `allow_unencrypted` accepts the weaker, labelled, unprotected export.
    `source_key` opens an encrypted source run export.

    Raises:
        Refused: a source is unreadable, a checkpoint is unknown or not carried,
            the output exists, or protection is required and not given.
    """
    destination = Path(out)
    master = export_key(key)
    export_key(source_key)  # refuses a malformed key before anything is read
    protection = ExportProtection(key=master, accept_unprotected=allow_unencrypted)
    found = Path(source)
    try:
        if checkpoint is None:
            return _export(found, destination, protection, views, project_protect_data)
        return _checkpoint_file(
            found, checkpoint, destination, source_key, protection, project_protect_data
        )
    except (RunExportError, StorageError, OSError, DeclarationError) as error:
        # A document that does not read (for example a lock) refuses the export
        # with the reason; it is not an internal error.
        if isinstance(error, StoreLayoutError):
            refusal = older_store_refusal(error, f"export to {destination}")
            if refusal is not None:
                raise refusal from error
        if isinstance(error, StorageRecoveryRequiredError):
            refuse(
                "store_needs_recovery",
                f"export to {destination}",
                str(error.details["why"]),
                str(error.details["fix"]),
            )
        older = version_refusal(error, f"export to {destination}")
        if older is not None:
            raise older from error
        head, required, _ = str(error).partition(PROTECTION_REQUIRED)
        if required:
            raise Refused(
                protection_required(f"export to {destination}", head)
            ) from error
        refuse(
            "export_failed",
            f"export to {destination}",
            str(error),
            "fix the cause above and export again; nothing was written",
        )


def _export(
    source: Path,
    out: Path,
    protection: ExportProtection,
    views: bool,
    project_protect_data: bool,
) -> Exported:
    directory = store_directory(source)
    if directory is None or source_kind(source) != "run_directory":
        refuse(
            "run_invalid",
            f"export of {source}",
            "a run export is written from a run directory",
            "name the directory that `start` was given",
        )
    report = create_run_export(
        directory,
        out,
        protection=protection,
        schemas=directory.parent / RUN_SCHEMAS,  # the run directory's
        views=views,
        project_protect_data=project_protect_data,
    )
    with RunStore(directory, read_only=True) as store:
        run_id = store.run()[0]
    return Exported(out, "run_export", report.content_root, (run_id,))


def _checkpoint_file(
    source: Path,
    name: str,
    out: Path,
    key: str | None,
    protection: ExportProtection,
    project_protect_data: bool,
) -> Exported:
    kind = source_kind(source)
    if kind == "checkpoint_file":
        refuse(
            "checkpoint_file_already_exported",
            f"export of checkpoint {name} from {source}",
            "the source is a checkpoint file already",
            "copy the file",
        )
    if kind == "run_directory":
        directory = store_directory(source)
        assert directory is not None
        with open_run(source) as history:
            run_id = history.run_id
            checkpoint, _ = history.find_checkpoint(name)
        mounted = create_checkpoint_file(
            directory,
            checkpoint.content_digest,
            out,
            protection=protection,
            project_protect_data=project_protect_data,
        )
        return Exported(
            out, "checkpoint_file", mounted.content_root, (run_id,), mounted.name
        )
    return _from_export(source, name, out, key, protection, project_protect_data)


def _from_export(
    source: Path,
    name: str,
    out: Path,
    key: str | None,
    protection: ExportProtection,
    project_protect_data: bool,
) -> Exported:
    with open_export_history(source, key) as history:
        info, cited_object = history.find_checkpoint(name)
        with reading(f"reading run export {source}"):
            material = history.checkpoint_material(info, cited_object)
        origin = material.origin
        mounted = create_checkpoint_file_from_export(
            material.objects,
            material.checkpoint,
            material.lock,
            None if origin is None else _frozen(origin),
            material.protect_data or project_protect_data,
            material.export_root,
            out,
            schemas=history.export_schemas(),
            protection=protection,
            substitution_checks=material.substitution_checks,
            containment_tags=material.containment_tags,
        )
        run_id = material.run_id
        return Exported(
            out, "checkpoint_file", mounted.content_root, (run_id,), mounted.name
        )


def _frozen(value: object) -> FrozenMap:
    return cast(FrozenMap, freeze_portable(value))


@dataclass(frozen=True, slots=True)
class GarbageReport:
    """What `gc` removed, or would remove."""

    deleted: bool
    """Whether the unreferenced objects were deleted: only `confirm` deletes, and
    nothing is deleted when there is nothing to delete."""
    objects: int
    """Stored objects that nothing in the store references."""
    bytes: int
    """The bytes their files hold in the store: pages that a kept object
    shares are not counted, since they stay."""


def _validate_checkpoints(store: RunStore) -> None:
    """Refuse unless every checkpoint document of the run validates.

    Roles are read from these documents, and collection deletes what they do not
    own, so an invalid `awere.checkpoint` or framework state must not pass as an
    empty owner.
    """
    for attempt_id, attempt in store.attempts():
        found: list[tuple[str, CitedObjectReference]] = []
        start = cast(Mapping[str, object], attempt["start"])
        if start.get("checkpoint") is not None:
            found.append(
                ("start of " + attempt_id, cited_object_from(start["checkpoint"]))
            )
        try:
            for sequence, record in store.iterate(
                attempt_id, only=(CHECKPOINT_PUBLISHED,)
            ):
                found.append(
                    (
                        f"{attempt_id} record {sequence}",
                        cited_object_from(record.payload["checkpoint"]),
                    )
                )
        except RecordError as error:
            older = version_refusal(error, "garbage collection")
            if older is not None:
                raise older from error
            raise
        for where, cited_object in found:
            try:
                checkpoint = Checkpoint.from_document(store.get_json(cited_object))
                state = read_state(store, checkpoint)
                if not isinstance(state, dict) or state.get("format") != STATE_FORMAT:
                    raise ValueError(f"the framework state is not an {STATE_FORMAT}")
            except (KeyError, TypeError, ValueError, StorageError) as error:
                older = version_refusal(error, "garbage collection")
                if older is not None:
                    raise older from error
                refuse(
                    "checkpoint_invalid",
                    "garbage collection",
                    f"the checkpoint document of {where} is invalid: {error!r}",
                    "inspect the store; nothing was deleted",
                )


def gc(run_dir: Path | str, *, confirm: bool = False) -> GarbageReport:
    """Report, and with `confirm` delete, the objects nothing in a run references.

    An object is referenced when a record of the store owns it through a declared
    role (S7 7.4.8), or it is in the closure of an owned object; quoting its
    reference in a value does not keep it. Nothing is deleted without `confirm`.
    Every checkpoint document and framework state is validated first. Checkpoints
    are not retired.

    Raises:
        Refused: the directory holds no run, confirmed collection finds a running
            attempt, a checkpoint document is invalid, or a reachable object is
            missing or corrupt.
    """
    location = Path(run_dir)
    directory = store_directory(location)
    if directory is None:
        refuse(
            "run_invalid",
            f"garbage collection of {location}",
            "the directory holds no working store",
            "pass the directory that `start` was given",
        )
    try:
        with RunStore(directory, read_only=not confirm) as run_store:
            if confirm:
                try:
                    run_store.claim()
                except StoreBusy:
                    refuse(
                        "attempt_running",
                        f"garbage collection of {location}",
                        "an attempt of the run is still running in this store",
                        "stop the attempt first",
                    )
            storage = run_store.storage
            with nullcontext() if confirm else storage.read_snapshot():
                _validate_checkpoints(run_store)
                garbage = collect_garbage(
                    storage, owned_digests(storage), delete=confirm
                )
            return GarbageReport(
                confirm and bool(garbage.objects or garbage.bytes),
                garbage.objects,
                garbage.bytes,
            )
    except StorageConflictError as error:
        refuse(
            "store_inconsistent",
            f"garbage collection of {location}",
            str(error),
            "inspect the store; nothing was deleted",
        )
