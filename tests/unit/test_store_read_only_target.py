"""How a read-only open classifies the sidecar files of a store (S7 7.4.1)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from awere.base.experiment_layout import DATABASE_FILENAME
from awere.storage import LocalStorage
from awere.storage.backend.sqlite import read_only_target
from awere.values.errors import StorageRecoveryRequiredError


@pytest.fixture
def store(tmp_path: Path) -> Path:
    root = tmp_path / "store"
    LocalStorage(root).close()
    return root


def _target(root: Path) -> str:
    return read_only_target(root / DATABASE_FILENAME, root)


def test_a_store_without_sidecars_is_opened_immutable(store: Path) -> None:
    assert not list(store.glob(DATABASE_FILENAME + "-*"))
    assert _target(store).endswith("?mode=ro&immutable=1")
    before = sorted(entry.name for entry in store.iterdir())
    with LocalStorage(store, read_only=True) as storage:
        assert storage.layout_version
    assert sorted(entry.name for entry in store.iterdir()) == before


def test_an_empty_log_holds_no_commits_and_is_still_immutable(store: Path) -> None:
    (store / (DATABASE_FILENAME + "-wal")).write_bytes(b"")
    assert _target(store).endswith("immutable=1")


def test_a_wal_index_means_a_live_store_read_through_sqlite(store: Path) -> None:
    (store / (DATABASE_FILENAME + "-shm")).write_bytes(b"\0" * 32768)
    assert _target(store).endswith("?mode=ro")


@pytest.mark.parametrize("sidecar", ["-wal", "-journal"])
def test_a_log_with_commits_and_no_index_or_a_journal_is_refused(
    store: Path, sidecar: str
) -> None:
    (store / (DATABASE_FILENAME + sidecar)).write_bytes(b"x" * 64)
    with pytest.raises(StorageRecoveryRequiredError) as caught:
        _target(store)
    details = caught.value.details
    assert details["stopped"] and details["why"] and details["fix"]
    assert "stopped:" in str(caught.value) and "fix:" in str(caught.value)
    with pytest.raises(StorageRecoveryRequiredError):
        LocalStorage(store, read_only=True)
    assert (store / (DATABASE_FILENAME + sidecar)).read_bytes() == b"x" * 64


def test_an_empty_rollback_journal_is_not_hot(store: Path) -> None:
    (store / (DATABASE_FILENAME + "-journal")).write_bytes(b"")
    assert _target(store).endswith("?mode=ro&immutable=1")
    with LocalStorage(store, read_only=True) as storage:
        assert storage.layout_version


def test_a_reader_of_a_stopped_store_follows_a_writer_that_changes_it(
    store: Path,
) -> None:
    with LocalStorage(store, read_only=True) as reader:
        assert reader._database._immutable
        before = len(reader.journal.list_streams())
        connection = sqlite3.connect(store / DATABASE_FILENAME)
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            connection.execute(f"PRAGMA user_version = {version + 1}")
            connection.commit()
        finally:
            connection.close()
        assert len(reader.journal.list_streams()) == before
        assert reader.sqlite_connection.execute("PRAGMA user_version").fetchone()[
            0
        ] == (version + 1)
