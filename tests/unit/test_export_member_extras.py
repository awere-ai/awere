"""S7A 7A.1: a container member carries no ZIP extra field but ZIP64."""

from __future__ import annotations

import shutil
import struct
import zipfile
from pathlib import Path

import pytest

from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from tests.support import export_fixtures

VECTORS = Path(__file__).resolve().parents[2] / "spec" / "vectors" / "exports"
FRESH = VECTORS / export_fixtures.TURN_BASED["fresh"]


def _rewrite(source: Path, target: Path, extra: bytes) -> None:
    """Copy `source` with `extra` on its first member."""
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w") as new:
        for index, info in enumerate(old.infolist()):
            data = old.read(info)
            if index == 0:
                info.extra = extra
            new.writestr(info, data)


def test_a_written_export_carries_no_extra_field() -> None:
    with zipfile.ZipFile(FRESH) as archive:
        assert all(info.extra == b"" for info in archive.infolist())


@pytest.mark.parametrize(
    "extra",
    [
        struct.pack("<HHI", 0x5455, 5, 0) + b"\x00",  # extended timestamp
    ],
)
def test_the_reader_refuses_an_extra_field_other_than_zip64(
    tmp_path: Path, extra: bytes
) -> None:
    damaged = tmp_path / "extra.awere-run"
    _rewrite(FRESH, damaged, extra)
    with pytest.raises(RunExportError, match="extra field"):
        inspect_run_export(damaged)


@pytest.mark.parametrize(
    "extra",
    [b"\x01", struct.pack("<HH", 0x7075, 1) + b"\x01"],  # malformed; Unicode path
)
def test_a_malformed_or_renaming_extra_field_is_refused(
    tmp_path: Path, extra: bytes
) -> None:
    damaged = tmp_path / "malformed.awere-run"
    _rewrite(FRESH, damaged, extra)
    with pytest.raises(RunExportError):
        inspect_run_export(damaged)


def test_the_reader_reads_the_export_again_without_extras(tmp_path: Path) -> None:
    copy = tmp_path / "copy.awere-run"
    shutil.copyfile(FRESH, copy)
    inspect_run_export(copy)


def test_member_names_with_terminal_controls_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "control.awere-run"
    shutil.copyfile(FRESH, path)
    with zipfile.ZipFile(path, "a") as archive:
        info = zipfile.ZipInfo("extra\n\x1b[2A\u202e")
        info.external_attr = 0o100600 << 16
        archive.writestr(info, b"")
    with pytest.raises(RunExportError, match="member path is unsafe"):
        inspect_run_export(path)
