"""Shared helpers of `awere.runs`: refusals, and what a path names."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from awere.base.experiment_layout import STORE, STORE_MARKER
from awere.base.lock.reading import DeclarationError
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.refusing import refuse
from awere.runs.refusals import version_refusal as version_refusal
from awere.values.errors import StorageError

type SourceKind = Literal["run_directory", "run_export", "checkpoint_file"]
"""What a path holds: a working store, a run export, or a checkpoint file."""


@contextmanager
def reading(what: str) -> Iterator[None]:
    """Turn the failures of reading a run's records and documents into `Refused`.

    The run or run export is damaged, truncated or not what it claims to be; the
    exceptions of the storage and run export layers stop here.
    """
    from awere.attempt.records import RecordError

    try:
        yield
    except Refused:
        raise
    except (
        StorageError,
        RecordError,
        DeclarationError,
        KeyError,
        ValueError,
        TypeError,
    ) as error:
        older = version_refusal(error, what)
        if older is not None:
            raise older from error
        raise Refused(
            Refusal(
                "history_unreadable",
                what,
                f"a record or document of the run cannot be read: {error}",
                "check that the run directory or run export is complete and unchanged",
                RefusalClass.ENGINEERING,
            )
        ) from error


def store_directory(path: Path) -> Path | None:
    """The working store at `path`, or in the run directory `path`, or None."""
    if (path / STORE_MARKER).is_file():
        return path
    if (path / STORE / STORE_MARKER).is_file():
        return path / STORE
    return None


def run_directory(path: Path) -> Path:
    """The run directory of `path` (a run directory, or its `store` below it)."""
    if (path / STORE / STORE_MARKER).is_file():
        return path
    if (path / STORE_MARKER).is_file() and path.name == STORE:
        return path.parent
    refuse(
        "run_invalid",
        f"use of {path}",
        "it is not a run directory: it has no working store",
        "pass the directory that `start` was given",
    )


def source_kind(path: Path) -> SourceKind:
    """Whether `path` is a working store, a run export or a checkpoint file."""
    if path.is_dir():
        if store_directory(path) is None:
            refuse(
                "run_invalid",
                f"opening {path}",
                "the directory holds no working store",
                "pass the directory that `start` was given, or a run export file",
            )
        return "run_directory"
    if not path.exists():
        refuse(
            "path_not_found",
            f"opening {path}",
            "there is no such file or directory",
            "check the path",
        )
    from awere.export.checkpoint_file import CHECKPOINT_FILE_FORMAT
    from awere.export.experiment_export import EXPERIMENT_EXPORT_FORMAT
    from awere.export.identify import export_format
    from awere.export.run_export import RUN_EXPORT_FORMAT, RunExportError

    try:
        container_format = export_format(path)
    except (OSError, ValueError, RunExportError) as error:
        version = version_refusal(error, f"opening {path}")
        if version is not None:
            raise version from error
        container_format = None
    if container_format == EXPERIMENT_EXPORT_FORMAT:
        refuse(
            "experiment_export_needs_init",
            f"opening {path}",
            "the file is an experiment export: it holds the runs, component pool and "
            "sources of a whole experiment, not one run",
            "create an experiment directory from it with `awere init DIR --from FILE`",
            RefusalClass.VALIDITY,
        )
    if container_format == RUN_EXPORT_FORMAT:
        return "run_export"
    if container_format == CHECKPOINT_FILE_FORMAT:
        return "checkpoint_file"
    refuse(
        "file_unknown",
        f"opening {path}",
        "the file is neither a run export nor a contract 1.0 checkpoint file",
        "pass a working store, a run export or a checkpoint file written by this release",
    )
