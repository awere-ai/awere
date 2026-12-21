"""Refuse structural inputs before unbounded reads or decompression."""

from __future__ import annotations

import os
import sqlite3
import struct
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from awere.base.digest import sha256_text
from awere.export.checkpoint_file import open_checkpoint_file
from awere.export.container import (
    STRUCTURAL_LIMIT,
    ObjectIndex,
    verify_schemas,
    zip_info,
)
from awere.export.entry_objects import ExportObjects
from awere.export.identify import export_format
from awere.export.publication import _MAGIC, _MARKER, staging
from awere.export.roles import OwnedObjects
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from awere.values.common import CitedObjectReference
from awere.values.errors import ObjectIntegrityError


def oversized_member(path: Path, name: str) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(zip_info(RunExportError, name), b"{}")
    data = bytearray(path.read_bytes())
    central = data.index(b"PK\x01\x02")
    struct.pack_into("<I", data, central + 24, STRUCTURAL_LIMIT + 1)
    path.write_bytes(data)


def checkpoint_reader(path: Path) -> None:
    with open_checkpoint_file(path):
        pytest.fail("the oversized checkpoint opened")


@pytest.mark.parametrize(
    ("name", "reader"),
    [
        ("checkpoint-file.json", export_format),
        ("manifest.json", inspect_run_export),
        ("checkpoint.json", checkpoint_reader),
    ],
)
def test_structural_root_is_bounded_before_reading(tmp_path, name, reader):
    path = tmp_path / "oversized.zip"
    oversized_member(path, name)
    with patch.object(
        zipfile.ZipFile, "open", side_effect=AssertionError("read member")
    ):
        with pytest.raises(RunExportError, match="structural member exceeds"):
            reader(path)


def test_checkpoint_identification_checks_zip_encoding_before_reading(tmp_path):
    path = tmp_path / "checkpoint.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("checkpoint-file.json", b"{}", compress_type=zipfile.ZIP_LZMA)
    with patch.object(
        zipfile.ZipFile, "open", side_effect=AssertionError("read member")
    ):
        with pytest.raises(RunExportError, match="unsupported ZIP encoding"):
            export_format(path)


def test_schema_and_object_documents_are_bounded_before_reading(tmp_path):
    path = tmp_path / "schema.zip"
    name = "schemas/demo/1.0.json"
    oversized_member(path, name)
    digest = sha256_text(b"{}")
    with (
        zipfile.ZipFile(path) as archive,
        patch.object(archive, "open", side_effect=AssertionError("read schema")),
    ):
        with pytest.raises(RunExportError, match="structural member exceeds"):
            verify_schemas(
                archive,
                archive.NameToInfo,
                [{"path": name, "digest": digest, "size": STRUCTURAL_LIMIT + 1}],
                {"demo@1.0": digest},
                set(),
            )

    members = Mock()
    objects = ExportObjects(members)
    reference = CitedObjectReference(
        "awere-object",
        digest,
        digest=digest,
        size=STRUCTURAL_LIMIT + 1,
        media_type="application/json",
    )
    with pytest.raises(ObjectIntegrityError, match="over-limit size"):
        objects.get_document(reference)
    members.getinfo.assert_not_called()
    members.open.assert_not_called()


def test_staging_sweeps_only_dead_load_and_export_directories(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "awere.export.publication.process_alive", lambda pid: pid == os.getpid()
    )
    stale_load = tmp_path / ".awere-load-123-12345678"
    stale_export = tmp_path / ".awere-export-123-12345678"
    live = tmp_path / f".awere-export-{os.getpid()}-12345678"
    unrelated = tmp_path / ".awere-load-123-local000"
    unrelated.mkdir()
    for path in (stale_load, stale_export, live):
        path.mkdir()
        (path / "private").write_text("staged content")
        (path / _MARKER).write_bytes(_MAGIC)
    symlink = tmp_path / ".awere-load-123-87654321"
    symlink.symlink_to(live, target_is_directory=True)
    with staging(tmp_path, loading=True) as path:
        assert Path(path).name.startswith(f".awere-load-{os.getpid()}-")
        assert not stale_load.exists() and not stale_export.exists()
        assert unrelated.is_dir() and live.is_dir() and symlink.is_symlink()


def test_sealed_inventory_and_closure_keep_sqlite_temp_tables_in_memory(monkeypatch):
    connect = sqlite3.connect
    calls = []

    def spy(name, **options):
        connection = connect(name, **options)
        calls.append((name, connection))
        return connection

    monkeypatch.setattr(sqlite3, "connect", spy)
    index = ObjectIndex(sealed=True)
    try:
        with OwnedObjects(ExportObjects(Mock()), RunExportError, sealed=True):
            assert [name for name, _ in calls] == [":memory:", ":memory:"]
            for _, db in calls:
                assert db.execute("PRAGMA temp_store").fetchone() == (2,)
    finally:
        index.close()


@pytest.mark.parametrize(
    ("name", "reader", "module"),
    [
        ("run-export.json", inspect_run_export, "verification"),
        ("checkpoint-file.json", checkpoint_reader, "checkpoint_file"),
    ],
)
def test_root_is_decoded_once_before_field_checks(tmp_path, name, reader, module):
    from awere.base.canonical import require_canonical_json

    path = tmp_path / "archive.zip"
    raw = b'{"format":"awere.' + name.removesuffix(".json").encode() + b'","version":1}'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(zip_info(RunExportError, name), raw)
    with patch(
        f"awere.export.{module}.require_canonical_json", wraps=require_canonical_json
    ) as decode:
        with pytest.raises(RunExportError):
            reader(path)
        decode.assert_called_once_with(raw)
