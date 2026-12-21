"""Unsupported export versions are refused before content is interpreted."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import pytest

from awere import runs
from awere.base.canonical import canonical_bytes
from awere.base.refusal import Refused
from awere.export.checkpoint_file import (
    CHECKPOINT_FILE_FORMAT,
    CHECKPOINT_FILE_VERSION,
)
from awere.export.checkpoint_file import ROOT_PATH as CHECKPOINT_FILE_ROOT
from awere.export.run_export import (
    RUN_EXPORT_FORMAT,
    RUN_EXPORT_ROOT,
    RUN_EXPORT_VERSION,
    RunExportError,
)
from awere.export.sealing import (
    ENVELOPE_PATH,
    SEALED_EXPORT_FORMAT,
    SEALED_EXPORT_VERSION,
)
from awere.export.verification import inspect_run_export
from awere.runs.materialize import load_run


def _unsupported(tmp_path: Path, format_id: str, member: str) -> Path:
    path = tmp_path / "unsupported.zip"
    info = zipfile.ZipInfo(member)
    info.external_attr = 0o100600 << 16
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(info, canonical_bytes({"format": format_id, "version": 0}))
    return path


@pytest.mark.parametrize(
    "member,format_id,supported",
    [
        (RUN_EXPORT_ROOT, RUN_EXPORT_FORMAT, RUN_EXPORT_VERSION),
        (ENVELOPE_PATH, SEALED_EXPORT_FORMAT, SEALED_EXPORT_VERSION),
        (CHECKPOINT_FILE_ROOT, CHECKPOINT_FILE_FORMAT, CHECKPOINT_FILE_VERSION),
    ],
    ids=["run", "sealed", "checkpoint"],
)
def test_an_unsupported_container_is_refused(
    tmp_path: Path, member: str, format_id: str, supported: int
) -> None:
    path = _unsupported(tmp_path, format_id, member)
    data = path.read_bytes()
    with pytest.raises(Refused) as refused:
        runs.open_run(path)
    refusal = refused.value.refusal
    assert refusal.code == "version_unsupported"
    assert format_id in refusal.why
    assert {"0", str(supported)} <= set(re.findall(r"\bversion (\d+)\b", refusal.why))
    assert path.read_bytes() == data


def test_an_unsupported_run_cannot_be_loaded(tmp_path: Path) -> None:
    source = _unsupported(tmp_path, RUN_EXPORT_FORMAT, RUN_EXPORT_ROOT)
    data = source.read_bytes()
    destination = tmp_path / "run"
    with pytest.raises(Refused) as refused:
        load_run(source, destination)
    assert refused.value.refusal.code == "version_unsupported"
    assert source.read_bytes() == data
    assert not destination.exists()


def test_an_unsupported_run_fails_direct_inspection(tmp_path: Path) -> None:
    with pytest.raises(RunExportError) as refused:
        inspect_run_export(_unsupported(tmp_path, RUN_EXPORT_FORMAT, RUN_EXPORT_ROOT))
    assert getattr(refused.value, "code") == "version_unsupported"
    message = str(refused.value)
    assert RUN_EXPORT_FORMAT in message
    assert {"0", str(RUN_EXPORT_VERSION)} <= set(
        re.findall(r"\bversion (\d+)\b", message)
    )
