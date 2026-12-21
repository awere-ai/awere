"""Which export a file is, told from its root member alone."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import cast

from awere.base.canonical import parse_json_bytes
from awere.base.versions import check_version
from awere.export.checkpoint_file import ROOT_PATH as CHECKPOINT_FILE_ROOT
from awere.export.container import structural_member
from awere.export.experiment_export import EXPERIMENT_EXPORT_FORMAT
from awere.export.experiment_export import ROOT_PATH as EXPERIMENT_EXPORT_ROOT
from awere.export.run_export import (
    RUN_EXPORT_FORMAT,
    RUN_EXPORT_ROOT,
    RunExportError,
)
from awere.export.sealing import (
    ENVELOPE_PATH,
    SEALED_EXPORT_FORMAT,
    SEALED_EXPORT_VERSION,
    envelope_bytes,
)

_NO_FORMAT = (
    "checkpoint-file.json declares no format; "
    "the file is damaged or is not a checkpoint file"
)


def export_format(path: Path) -> str:
    """Format identifier of an export file, read from its root member only.

    A run export names `RUN_EXPORT_FORMAT`; a checkpoint file names the
    `format` its `checkpoint-file.json` declares, which the caller compares with the
    formats it reads. A sealed export is
    told apart by its plaintext envelope, which names the container it holds.
    """
    import zipfile

    try:
        with zipfile.ZipFile(path, "r") as archive:
            names = set(archive.namelist())
            sealed = (
                envelope_bytes(archive, RunExportError)
                if ENVELOPE_PATH in names
                else None
            )
            checkpoint = (
                structural_member(archive, archive.getinfo(CHECKPOINT_FILE_ROOT))
                if sealed is None and CHECKPOINT_FILE_ROOT in names
                else None
            )
    except (OSError, UnicodeError, zipfile.BadZipFile) as error:
        raise RunExportError(
            "export file cannot be opened; check the path and that it is a zip file"
        ) from error
    if sealed is not None:
        # A sealed export keeps its root encrypted; the plaintext envelope names
        # the container format it holds (S7A 7A.5).
        try:
            header = parse_json_bytes(sealed)
        except ValueError as error:
            raise RunExportError(_NO_FORMAT) from error
        check_version(
            header, SEALED_EXPORT_FORMAT, RunExportError, highest=SEALED_EXPORT_VERSION
        )
        try:
            container = cast(Mapping[str, Mapping[str, object]], header)["container"][
                "format"
            ]
        except (ValueError, KeyError, TypeError) as error:
            raise RunExportError(_NO_FORMAT) from error
        if not isinstance(container, str):
            raise RunExportError(_NO_FORMAT)
        return container
    if checkpoint is not None:
        try:
            declared = cast(Mapping[str, object], parse_json_bytes(checkpoint))[
                "format"
            ]
        except (ValueError, KeyError, TypeError) as error:
            raise RunExportError(_NO_FORMAT) from error
        if not isinstance(declared, str):
            raise RunExportError(_NO_FORMAT)
        return declared
    if EXPERIMENT_EXPORT_ROOT in names:
        return EXPERIMENT_EXPORT_FORMAT
    if RUN_EXPORT_ROOT in names:
        return RUN_EXPORT_FORMAT
    raise RunExportError(
        "file is neither a run export nor a checkpoint file; pass a file written by `export`"
    )
