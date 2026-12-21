"""Test schema versions, transactions, journals, objects and checkpoint closures."""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from awere.attempt.checkpoints import Published
from awere.attempt.preparation import list_checkpoints
from awere.attempt.records import (
    CHECKPOINT_PUBLISHED,
    EVIDENCE,
    FRAMEWORK_EVENT,
    Record,
)
from awere.attempt.store import RunStore, cited_object_doc, cited_object_from
from awere.base.refusal import RefusalClass, Refused
from awere.storage import LocalObjectStore, LocalStorage, inspect_storage
from awere.storage.backend import sqlite as sqlite_backend
from awere.storage.backend.sqlite import (
    LAYOUT_VERSION,
    SQLiteDatabase,
    preflight_read_write_open,
)
from awere.storage.closure import reachable_objects
from awere.storage.objects import OBJECT_SCHEME
from awere.storage.objects.store import ROW_BYTES
from awere.storage.record_roles import document_reader, journal_roots
from awere.storage.repositories.history_index import (
    chain_start,
    chain_step,
    indexed_cut,
)
from awere.storage.repositories.journal import LocalJournalStore
from awere.values.common import CitedObjectReference, FrozenMap
from awere.values.errors import (
    ContractValidationError,
    ObjectIntegrityError,
    ObjectNotFoundError,
    RevisionConflictError,
    StoreLayoutError,
    TransactionStateError,
)
from awere.values.storage import (
    JournalStore,
    JournalStreamId,
    MetadataKind,
    ObjectStore,
    RunId,
)
from tests.support.run_fixture import Fixture, paged_run
from tests.support.store_rows import replace_row

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def finished(tmp_path_factory: pytest.TempPathFactory) -> Fixture:
    """A finished harness run with six checkpoints: the source of copies."""
    return paged_run(tmp_path_factory.mktemp("storage"), "stored", checkpoints=6)


@pytest.fixture
def copy(finished: Fixture, tmp_path: Path) -> Path:
    """A private copy of the finished run's working store."""
    target = tmp_path / "store"
    shutil.copytree(finished.store, target)
    return target


def _object_path(root: Path, cited_object: CitedObjectReference) -> Path:
    assert cited_object.digest is not None
    return root / "objects" / ("sha256-" + cited_object.digest.removeprefix("sha256:"))


def _attempt(root: Path) -> str:
    with RunStore(root, read_only=True) as store:
        ((attempt, _),) = store.attempts()
    return attempt


def _assert_chained(storage: LocalStorage, stream: JournalStreamId) -> None:
    """The stored chained digest at every position equals the fold of the records."""
    chain = chain_start(stream.value)
    for record in storage.journal.read(stream):
        chain = chain_step(chain.value, record)
        assert indexed_cut(storage, stream, record.sequence) == chain


def _tree_digests(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.name.endswith("-shm")
    }


# Schema and opening -------------------------------------------------------------------


def test_first_open_creates_the_schema_reopen_is_idempotent_and_pragmas_are_durable(
    finished: Fixture, tmp_path: Path
) -> None:
    root = tmp_path / "storage"
    with RunStore(root) as store:
        assert store.storage.layout_version == LAYOUT_VERSION
        connection = sqlite3.connect(root / "metadata.sqlite")
        try:
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
        finally:
            connection.close()
    with RunStore(root) as reopened:
        assert reopened.storage.layout_version == LAYOUT_VERSION
    database = SQLiteDatabase(root)
    try:
        assert database.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert database.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5_000
        assert database.connection.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        database.close()
    assert (root / "objects").is_dir()
    assert (root / "temporary").is_dir()
    assert root.stat().st_mode & 0o077 == 0
    assert (root / "metadata.sqlite").stat().st_mode & 0o077 == 0
    # The store a run left is at the current schema and opens read-only unchanged.
    with LocalStorage(finished.store, read_only=True) as storage:
        assert storage.layout_version == LAYOUT_VERSION


def _insert_future(root: Path) -> None:
    connection = sqlite3.connect(root / "metadata.sqlite")
    try:
        connection.execute("UPDATE store_layout SET version = version + 1")
        connection.commit()
    finally:
        connection.close()


def test_newer_schema_is_rejected(copy: Path) -> None:
    _insert_future(copy)
    with pytest.raises(StoreLayoutError, match="this release reads version 1"):
        LocalStorage(copy)
    from awere.base.refusal import Refused

    with pytest.raises(Refused) as refused:
        RunStore(copy, read_only=True)
    assert refused.value.refusal.code == "version_unsupported"


def _older_store(root: Path) -> None:
    """Synthetic unsupported schema: current files with a different version."""
    with LocalStorage(root):
        pass
    with sqlite3.connect(root / "metadata.sqlite") as connection:
        connection.execute("UPDATE store_layout SET version = 12")
    connection.close()


def test_older_schema_is_refused_without_touching_it(tmp_path: Path) -> None:
    root = tmp_path / "older"
    _older_store(root)
    before = _tree_digests(root)
    with pytest.raises(
        StoreLayoutError, match="version 12 of awere.store-layout"
    ) as raised:
        LocalStorage(root)
    assert getattr(raised.value, "code", None) == "version_unsupported"
    with pytest.raises(StoreLayoutError, match="version 12 of awere.store-layout"):
        SQLiteDatabase(root)
    assert _tree_digests(root) == before
    # A read-only open of an older schema is refused as well.
    with pytest.raises(StoreLayoutError, match="version 12 of awere.store-layout"):
        LocalStorage(root, read_only=True)
    # Read-only connections may leave empty WAL sidecars; the database is unchanged.
    assert _tree_digests(root)["metadata.sqlite"] == before["metadata.sqlite"]


def test_unsupported_store_schema_with_a_current_lock_reports_supported_version(
    tmp_path: Path,
) -> None:
    """A current lock identifies the run even when the store schema is unsupported."""
    root = tmp_path / "unsupported"
    _older_store(root)
    connection = sqlite3.connect(root / "metadata.sqlite")
    try:
        connection.execute(
            "UPDATE metadata_records SET payload_json = CAST(replace(CAST(payload_json "
            "AS TEXT), 'run-lock', 'lock') AS BLOB) WHERE kind = 'run'"
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(
        StoreLayoutError, match="this release reads version 1"
    ) as raised:
        LocalStorage(root)
    assert getattr(raised.value, "code", None) == "version_unsupported"


def _root_state(root: Path) -> tuple[int, int, list[str], str]:
    status = root.stat()
    return (
        status.st_mode & 0o7777,
        status.st_mtime_ns,
        sorted(path.name for path in root.iterdir()),
        hashlib.sha256((root / "metadata.sqlite").read_bytes()).hexdigest(),
    )


@pytest.mark.parametrize("sidecars", [False, True], ids=["checkpointed", "sidecars"])
@pytest.mark.parametrize("schema", ["older", "newer"])
def test_refused_read_write_open_leaves_root_metadata_unchanged(
    copy: Path, tmp_path: Path, schema: str, sidecars: bool
) -> None:
    root = tmp_path / schema
    if schema == "older":
        _older_store(root)
    else:
        shutil.copytree(copy, root)
        _insert_future(root)
    if sidecars:
        # A read-only reader leaves the WAL and index files behind.
        reader = sqlite3.connect(
            f"{(root / 'metadata.sqlite').as_uri()}?mode=ro", uri=True
        )
        try:
            reader.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        finally:
            reader.close()
        assert (root / "metadata.sqlite-wal").exists()
        assert (root / "metadata.sqlite-shm").exists()
    root.chmod(0o755)
    before = _root_state(root)
    with pytest.raises(StoreLayoutError, match="this release reads version 1"):
        LocalStorage(root)
    assert _root_state(root) == before
    assert _root_state(root)[0] == 0o755


def test_preflight_defers_unusual_sidecar_states_to_the_authoritative_open(
    tmp_path: Path,
) -> None:
    root = tmp_path / "older"
    _older_store(root)
    # A stray WAL without its index cannot be read without creating a file.
    with sqlite3.connect(root / "metadata.sqlite") as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("UPDATE store_layout SET version = 12")
        writer.commit()
        wal = (root / "metadata.sqlite-wal").read_bytes()
    # SQLite only drops the sidecars when the last connection is closed.
    writer.close()
    (root / "metadata.sqlite-wal").write_bytes(wal)
    before = _root_state(root)
    preflight_read_write_open(root)
    assert _root_state(root) == before
    with pytest.raises(StoreLayoutError, match="version 12 of awere.store-layout"):
        LocalStorage(root)


def test_existing_current_root_is_still_hardened_on_read_write_open(
    copy: Path,
) -> None:
    copy.chmod(0o755)
    with LocalStorage(copy) as storage:
        assert storage.layout_version == LAYOUT_VERSION
    assert copy.stat().st_mode & 0o7777 == 0o700


def test_a_failed_schema_creation_leaves_an_empty_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "creation-failure"
    root.mkdir()
    monkeypatch.setattr(
        sqlite_backend,
        "LAYOUT",
        (*sqlite_backend.LAYOUT, "THIS IS NOT VALID SQL"),
    )
    with pytest.raises(StoreLayoutError, match="store layout creation failed"):
        SQLiteDatabase(root)
    connection = sqlite3.connect(root / "metadata.sqlite")
    try:
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []
    finally:
        connection.close()


def test_a_changed_schema_is_refused(copy: Path) -> None:
    connection = sqlite3.connect(copy / "metadata.sqlite")
    try:
        connection.execute("UPDATE store_layout SET layout_id = ?", ("other",))
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(StoreLayoutError, match="store layout was changed"):
        LocalStorage(copy)


def test_a_changed_layout_checksum_is_refused_without_guessing_its_writer(
    copy: Path,
) -> None:
    with sqlite3.connect(copy / "metadata.sqlite") as connection:
        connection.execute("UPDATE store_layout SET checksum = ?", ("0" * 64,))
    before = _tree_digests(copy)
    with pytest.raises(StoreLayoutError, match="a development build of AWERE wrote"):
        LocalStorage(copy)
    assert _tree_digests(copy) == before


# Inspection ----------------------------------------------------------------------------


def test_the_store_inspection_report_audits_records_and_journal_chains(
    copy: Path,
) -> None:
    attempt = _attempt(copy)
    report = inspect_storage(copy)
    assert report.layout_version == LAYOUT_VERSION
    assert [(item["kind"], item["identity"]) for item in report.metadata] == [
        ("attempt", attempt),
        ("run", "stored"),
    ]
    (journal,) = report.journals
    with LocalStorage(copy, read_only=True) as storage:
        stream = JournalStreamId(f"journal:{attempt}")
        last = storage.journal.list_streams()[0].last_sequence
        assert journal["stream_id"] == stream.value
        assert journal["record_count"] == last
        assert indexed_cut(storage, stream, last) is not None
        assert journal["journal_digest"] == indexed_cut(storage, stream, last).value  # ty: ignore[unresolved-attribute]
    assert report.document() == inspect_storage(copy).document()
    assert "root" not in str(report.document())


def test_the_store_inspection_report_refuses_a_journal_that_differs_from_its_chain(
    copy: Path,
) -> None:
    connection = sqlite3.connect(copy / "metadata.sqlite")
    try:
        connection.execute("DROP TRIGGER journal_integrity_no_update")
        connection.execute(
            "UPDATE journal_integrity SET chain_digest = ? WHERE sequence = 2",
            ("sha256:" + "0" * 64,),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ValueError, match="differs from its chained digest at record 2"):
        inspect_storage(copy)


def test_the_store_inspection_report_verifies_the_objects_records_cite(
    copy: Path,
) -> None:
    with RunStore(copy, read_only=True) as store:
        lock = cited_object_from(store.run()[1]["lock"])
    replace_row(copy, str(lock.digest), b"{}")
    with pytest.raises(ObjectIntegrityError):
        inspect_storage(copy)


# Metadata and transactions -----------------------------------------------------------


def test_run_and_attempt_records_have_revisions_that_conflict(copy: Path) -> None:
    with RunStore(copy) as store:
        run_id, payload = store.run()
        record = store.storage.metadata.get(MetadataKind.RUN, RunId(run_id))
        assert record is not None and record.revision >= 1
        revision = record.revision
        store.update_run({"note": "first"})
        updated = store.storage.metadata.get(MetadataKind.RUN, RunId(run_id))
        assert updated is not None and updated.revision == revision + 1
        with pytest.raises(RevisionConflictError):
            store.storage.metadata.update(
                MetadataKind.RUN,
                RunId(run_id),
                FrozenMap({**payload, "note": "stale"}),
                expected_revision=revision,
            )
        assert store.run()[1]["note"] == "first"


def test_transaction_rollback_is_atomic_and_does_not_consume_sequence(
    copy: Path,
) -> None:
    attempt = _attempt(copy)
    stream = JournalStreamId(f"journal:{attempt}")
    event = Record(FRAMEWORK_EVENT, {"visible": False})
    with RunStore(copy) as store:
        storage = store.storage
        before = store.last_sequence(attempt)
        current = storage.metadata.get(MetadataKind.RUN, RunId("stored"))
        assert current is not None
        run_revision = current.revision
        with pytest.raises(RuntimeError, match="injected"):
            with storage._transaction() as transaction:
                transaction.metadata.update(
                    MetadataKind.RUN,
                    RunId("stored"),
                    FrozenMap({"rolled": "back"}),
                    expected_revision=run_revision,
                )
                appended = transaction.journal.append(
                    stream,
                    event.record_type,
                    FrozenMap(event.payload),
                )
                assert appended.sequence == before + 1
                raise RuntimeError("injected rollback")
        assert "rolled" not in store.run()[1]
        assert store.last_sequence(attempt) == before

        # A constraint failure rolls the whole transaction back too.
        with pytest.raises(ContractValidationError, match="record type"):
            with storage._transaction() as transaction:
                transaction.journal.append(
                    stream, event.record_type, FrozenMap({"ok": 1})
                )
                transaction.journal.append(stream, "", FrozenMap())
        assert store.last_sequence(attempt) == before
        _assert_chained(storage, stream)
        # The next committed record takes the next sequence.
        committed = store.append(attempt, [Record(FRAMEWORK_EVENT, {"visible": True})])
        assert committed == before + 1
        _assert_chained(storage, stream)
        assert indexed_cut(storage, stream, committed) is not None
        assert indexed_cut(storage, stream, committed + 1) is None
        with storage._transaction() as transaction:
            transaction.journal.append(stream, event.record_type, FrozenMap({"x": 1}))
            transaction.rollback()
        assert store.last_sequence(attempt) == committed


def test_uncommitted_rows_are_invisible_to_a_separate_reader_and_nesting_fails(
    copy: Path,
) -> None:
    attempt = _attempt(copy)
    stream = JournalStreamId(f"journal:{attempt}")
    writer = LocalStorage(copy)
    reader = LocalStorage(copy)
    try:
        count = len(reader.journal.read(stream))
        with writer._transaction() as transaction:
            transaction.journal.append(stream, FRAMEWORK_EVENT, FrozenMap({"p": 1}))
            assert len(reader.journal.read(stream)) == count
            with pytest.raises(TransactionStateError, match="nested"):
                with writer.transaction():
                    pass
            with pytest.raises(TransactionStateError, match="transaction-bound"):
                writer.metadata.create(
                    MetadataKind.RUN, RunId("wrong-view"), FrozenMap()
                )
        assert len(reader.journal.read(stream)) == count + 1
    finally:
        reader.close()
        assert not reader.journal._decoded
        writer.close()


# The journal -----------------------------------------------------------------------


def test_journal_sequences_ranges_reopen_and_database_append_only_triggers(
    copy: Path,
) -> None:
    attempt = _attempt(copy)
    stream = JournalStreamId(f"journal:{attempt}")
    other = JournalStreamId("journal:other")
    with RunStore(copy) as store:
        storage = store.storage
        total = store.last_sequence(attempt)
        records = storage.journal.read(stream)
        assert [value.sequence for value in records] == list(range(1, total + 1))
        assert [
            value.sequence
            for value in storage.journal.read(stream, start_sequence=2, stop_sequence=3)
        ] == [2, 3]
        assert storage.journal.latest(stream) == records[-1]
        published = storage.journal.latest(stream, record_types=(CHECKPOINT_PUBLISHED,))
        assert published is not None
        assert published.record_type == CHECKPOINT_PUBLISHED
        assert (
            published
            == [r for r in records if r.record_type == CHECKPOINT_PUBLISHED][-1]
        )
        assert storage.journal.latest(stream, record_types=("absent",)) is None
        with pytest.raises(ValueError, match="nonempty"):
            storage.journal.latest(stream, record_types=("",))
        with pytest.raises(ValueError, match="unique"):
            storage.journal.latest(stream, record_types=(EVIDENCE, EVIDENCE))
        # Streams count their sequences independently.
        first = storage.journal.append(other, FRAMEWORK_EVENT, FrozenMap())
        assert first.sequence == 1
        assert store.last_sequence(attempt) == total
    with LocalStorage(copy) as reopened:
        assert [value.sequence for value in reopened.journal.read(stream)] == list(
            range(1, total + 1)
        )
        _assert_chained(reopened, stream)
        assert indexed_cut(reopened, stream, total) is not None
    connection = sqlite3.connect(copy / "metadata.sqlite")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE journal_records SET record_type = 'changed' WHERE stream_id = ?",
                (stream.value,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "DELETE FROM journal_records WHERE stream_id = ?", (stream.value,)
            )
    finally:
        connection.close()


def test_a_journal_payload_is_a_mapping_never_an_cited_object_reference(
    copy: Path,
) -> None:
    """Contract 1.0 has no object payload kind."""
    stream = JournalStreamId("journal:artifacts")
    with LocalStorage(copy) as storage:
        cited_object = storage.objects.put(b"journal payload")
        with pytest.raises(TypeError, match="FrozenMap"):
            storage.journal.append(stream, "object-boundary", cited_object)  # ty: ignore[invalid-argument-type]
        assert storage.journal.read(stream) == ()


@pytest.mark.parametrize(
    ("column", "value", "error"),
    (
        ("payload_json", b'{"value":2}', "digest differs"),
        ("payload_json", b'{"value": 1}', "not canonical"),
        ("payload_json", b'{"value":1,"value":1}', "strict UTF-8 JSON"),
        ("payload_digest", "sha256:" + "0" * 64, "digest differs"),
    ),
)
def test_repeated_journal_read_revalidates_changed_database_bytes(
    copy: Path, column: str, value: object, error: str
) -> None:
    attempt = _attempt(copy)
    stream = JournalStreamId(f"journal:{attempt}")
    with RunStore(copy) as store:
        store.append(attempt, [Record(FRAMEWORK_EVENT, {"value": 1})])
        last = store.last_sequence(attempt)
        records = store.storage.journal.read(stream)
        assert store.storage.journal.read(stream) == records
        with sqlite3.connect(copy / "metadata.sqlite") as connection:
            connection.execute("DROP TRIGGER journal_records_no_update")
            connection.execute(
                f"UPDATE journal_records SET {column} = ? WHERE sequence = ?",
                (value, last),
            )
        with pytest.raises((ValueError, ContractValidationError), match=error):
            store.storage.journal.read(stream)


def test_repeated_journal_read_observes_metadata_and_other_writer(copy: Path) -> None:
    attempt = _attempt(copy)
    stream = JournalStreamId(f"journal:{attempt}")
    with LocalStorage(copy) as writer, LocalStorage(copy, read_only=True) as reader:
        before = reader.journal.read(stream)
        with sqlite3.connect(copy / "metadata.sqlite") as connection:
            connection.execute("DROP TRIGGER journal_records_no_update")
            connection.execute(
                "UPDATE journal_records SET record_type = 'changed' WHERE sequence = 1"
            )
        second = writer.journal.append(stream, FRAMEWORK_EVENT, FrozenMap({"value": 2}))
        after = reader.journal.read(stream)
        assert after == (replace(before[0], record_type="changed"), *before[1:], second)
        assert reader.journal.read(
            stream, start_sequence=second.sequence, stop_sequence=second.sequence
        ) == (second,)
        reader.close()
        with pytest.raises(TransactionStateError, match="closed"):
            reader.journal.read(stream)


def test_journal_read_cache_respects_rollback_and_retention_bounds(
    tmp_path: Path,
) -> None:
    stream = JournalStreamId("stream")
    with LocalStorage(tmp_path / "journal-bounds") as storage:
        with storage.transaction() as transaction:
            transaction.journal.append(stream, "rolled-back", FrozenMap({"value": 0}))
            assert len(transaction.journal.read(stream)) == 1
            transaction.rollback()
        assert storage.journal.read(stream) == ()
        for index in range(1030):
            storage.journal.append(stream, "kept", FrozenMap({"value": index}))
        expected = storage.journal.read(stream)
        assert expected[0].record_type == "kept"
        assert storage.journal.read(stream) == expected
        assert isinstance(storage.journal, LocalJournalStore)
        assert len(storage.journal._decoded) <= 1024
        large = storage.journal.append(
            stream,
            "large",
            FrozenMap({"text": "x" * (5 * 1024 * 1024)}),
        )
        assert storage.journal.read(stream, start_sequence=1031) == (large,)
        assert storage.journal._decoded_bytes <= 4 * 1024 * 1024


def test_the_journal_interface_keeps_its_scan_fallback_for_latest() -> None:
    class Bare(JournalStore):
        def append(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        def read(self, *args: Any, **kwargs: Any) -> Any:
            return ()

        def list_streams(self) -> Any:
            return ()

    adapter = Bare()
    assert adapter.latest(JournalStreamId("bare")) is None
    with pytest.raises(ValueError, match="unique"):
        adapter.latest(JournalStreamId("bare"), record_types=("event", "event"))


# Objects ----------------------------------------------------------------------------


def test_objects_are_atomic_idempotent_canonical_and_temporary_files_are_ignored(
    tmp_path: Path,
) -> None:
    root = tmp_path / "objects"
    data = b"durable object" * 75_000  # a file, not a row
    with LocalStorage(root) as storage:
        cited_object = storage.objects.put(data, media_type="text/plain")
        assert cited_object.scheme == OBJECT_SCHEME
        assert cited_object.locator == cited_object.digest
        assert cited_object.size == len(data)
        path = _object_path(root, cited_object)
        first_stat = path.stat()
        assert storage.objects.put(data, media_type="text/plain") == cited_object
        assert path.stat().st_ino == first_stat.st_ino
        assert storage.objects.get(cited_object) == data

        stale = root / "temporary" / "unpublished"
        stale.write_bytes(b"not an object")
        missing = CitedObjectReference(
            OBJECT_SCHEME,
            f"sha256:{'f' * 64}",
            digest=f"sha256:{'f' * 64}",
            size=13,
        )
        with pytest.raises(ObjectNotFoundError):
            storage.objects.get(missing)
        assert stale.is_file()


def test_object_missing_wrong_size_wrong_digest_truncation_and_alteration(
    tmp_path: Path,
) -> None:
    root = tmp_path / "corruption"
    with LocalStorage(root) as storage:
        cited_object = storage.objects.put(b"abcdefgh")
        large = storage.objects.put(b"abcdefgh" * 132_000)
        with storage._transaction():
            pass  # the row is committed
        wrong_size = replace(cited_object, size=7)
        with pytest.raises(ObjectIntegrityError):
            storage.objects.verify(wrong_size)

        replace_row(root, str(cited_object.digest), b"abcd")
        with pytest.raises(ObjectIntegrityError):
            storage.objects.verify(cited_object)
        replace_row(root, str(cited_object.digest), b"ABCDEFGH")
        with pytest.raises(ObjectIntegrityError):
            storage.objects.get(cited_object)
        path = _object_path(root, large)
        path.write_bytes(b"abcd")
        with pytest.raises(ObjectIntegrityError):
            storage.objects.verify(large)
        path.write_bytes(b"ABCDEFGH" * 132_000)
        with pytest.raises(ObjectIntegrityError):
            storage.objects.get(large)

        wrong_digest = f"sha256:{'e' * 64}"
        (root / "objects" / ("sha256-" + "e" * 64)).write_bytes(b"abcdefgh" * 132_000)
        with pytest.raises(ObjectIntegrityError):
            storage.objects.verify(
                CitedObjectReference(
                    OBJECT_SCHEME, wrong_digest, digest=wrong_digest, size=1_056_000
                )
            )
        with pytest.raises(ObjectIntegrityError, match="canonical"):
            storage.objects.verify(
                CitedObjectReference(
                    OBJECT_SCHEME,
                    "../../outside",
                    digest=cited_object.digest,
                    size=8,
                )
            )
        assert not (tmp_path / "outside").exists()


def test_committed_run_state_survives_close_and_reopen(
    finished: Fixture, tmp_path: Path
) -> None:
    with LocalStorage(finished.store, read_only=True) as first:
        metadata = first.metadata.list()
        streams = first.journal.list_streams()
        records = {s.stream_id.value: first.journal.read(s.stream_id) for s in streams}
    with LocalStorage(finished.store, read_only=True) as second:
        assert second.metadata.list() == metadata
        assert second.journal.list_streams() == streams
        for stream in streams:
            assert (
                second.journal.read(stream.stream_id) == records[stream.stream_id.value]
            )
    assert {record.kind for record in metadata} == {
        MetadataKind.RUN,
        MetadataKind.ATTEMPT,
    }


def test_storage_rejects_use_after_close(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path / "closed")
    storage.close()
    storage.close()
    with pytest.raises(TransactionStateError, match="closed"):
        storage.metadata.list()


# Published checkpoints and verified closures ---
#
# Only the 0.4 checkpoint repository asked `reachable_objects` to reuse a verified
# closure; contract 1.0 walks a checkpoint's closure in full when it restores or
# exports it. The memo is shared storage code and is exercised here directly,
# on the objects a checkpoint owns by role.--------------------------------


def _roots(
    objects: ObjectStore, published: Published
) -> tuple[CitedObjectReference, ...]:
    """The roots a checkpoint's closure starts from (the document and what it owns)."""
    owned = journal_roots(
        CHECKPOINT_PUBLISHED,
        {"checkpoint": cited_object_doc(published.object)},
        ValueError,
        document_reader(objects),
    )
    return (published.object, *(cited_object for _, cited_object in owned))


def _first(root: Path) -> tuple[Published, tuple[CitedObjectReference, ...]]:
    with RunStore(root, read_only=True) as store:
        published = list_checkpoints(store)[0].published
        return published, _roots(store.storage.objects, published)


def _leaf(
    objects: ObjectStore, roots: tuple[CitedObjectReference, ...]
) -> CitedObjectReference:
    """A binary entry's object among the roots of a checkpoint's closure."""
    closure = reachable_objects(objects, roots)
    return next(
        value
        for value in closure
        if value.media_type == "application/octet-stream" and value in roots[1:]
    )


def _count(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    verified: list[str] = []
    original = LocalObjectStore.verify

    def verify(store: LocalObjectStore, cited_object: CitedObjectReference) -> Any:
        verified.append(str(cited_object.digest))
        return original(store, cited_object)

    monkeypatch.setattr(LocalObjectStore, "verify", verify)
    return verified


def _rows(closure: tuple[CitedObjectReference, ...]) -> list[str]:
    """The closure's objects kept as rows, which every walk verifies."""
    return sorted(str(r.digest) for r in closure if (r.size or 0) <= ROW_BYTES)


def _remember(root: Path) -> tuple[CitedObjectReference, ...]:
    """Walk a checkpoint's closure once, as a capture does, so the store remembers it."""
    published, roots = _first(root)
    with LocalStorage(root) as storage:
        reachable_objects(storage.objects, roots)
    del published
    return roots


def test_a_new_store_object_reads_a_walked_closure_without_hashing_it(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roots = _remember(copy)
    verified = _count(monkeypatch)
    with LocalStorage(copy, read_only=True) as reader:
        found = reachable_objects(reader.objects, roots, reuse_verified=True)
    assert found and sorted(verified) == _rows(found)
    # A walk that does not ask for reuse always verifies the whole closure.
    with LocalStorage(copy, read_only=True) as reader:
        assert reachable_objects(reader.objects, roots) == found
    assert verified


def test_a_copy_of_the_store_has_its_own_record(
    copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roots = _remember(copy)
    second = tmp_path / "second"
    shutil.copytree(copy, second)
    # Same digests, different files and root: nothing was verified through the
    # copy, so it is verified in full; the original stays trusted.
    verified = _count(monkeypatch)
    with LocalStorage(second, read_only=True) as reader:
        reachable_objects(reader.objects, roots, reuse_verified=True)
    assert verified
    verified.clear()
    with LocalStorage(copy, read_only=True) as reader:
        found = reachable_objects(reader.objects, roots, reuse_verified=True)
    assert sorted(verified) == _rows(found)


def _replace_object(path: Path, data: bytes) -> None:
    replacement = path.with_name(path.name + ".replacement")
    replacement.write_bytes(data)
    replacement.replace(path)


def _corrupt(root: Path, cited_object: CitedObjectReference, mutation: str) -> None:
    if (cited_object.size or 0) <= ROW_BYTES:
        with LocalStorage(root, read_only=True) as reader:
            original = reader.objects.get(cited_object)
        replace_row(
            root, str(cited_object.digest), bytes([original[0] ^ 0xFF]) + original[1:]
        )
        return
    path = _object_path(root, cited_object)
    original = path.read_bytes()
    corrupt = bytes([original[0] ^ 0xFF]) + original[1:]
    if mutation == "in_place":
        # Same size, and the modification time is put back: only the change time
        # records the write.
        before = os.stat(path)
        with path.open("r+b") as stream:
            stream.write(corrupt[:1])
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    else:
        _replace_object(path, corrupt)


@pytest.mark.parametrize("mutation", ["in_place", "rename"])
def test_a_changed_object_is_verified_again_by_a_new_store_object(
    copy: Path, mutation: str
) -> None:
    roots = _remember(copy)
    with LocalStorage(copy, read_only=True) as reader:
        leaf = _leaf(reader.objects, roots)
    _corrupt(copy, leaf, mutation)
    with LocalStorage(copy, read_only=True) as reader:
        with pytest.raises(ObjectIntegrityError):
            reachable_objects(reader.objects, roots, reuse_verified=True)
        with pytest.raises(ObjectIntegrityError):
            reachable_objects(reader.objects, roots)


@pytest.mark.parametrize("mutation", ["in_place", "rename"])
def test_same_process_object_mutation_defeats_verified_closure_reuse(
    copy: Path, mutation: str
) -> None:
    published, roots = _first(copy)
    with LocalStorage(copy) as storage:
        reachable_objects(storage.objects, roots)
        leaf = _leaf(storage.objects, roots)
        _corrupt(copy, leaf, mutation)
        # Another walk with reuse, in the same process, verifies the mutated
        # dependency again and refuses it.
        with pytest.raises(ObjectIntegrityError):
            reachable_objects(storage.objects, roots, reuse_verified=True)
    del published


def test_a_restored_object_is_trusted_only_after_it_is_verified_again(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roots = _remember(copy)
    with LocalStorage(copy, read_only=True) as reader:
        leaf = _leaf(reader.objects, roots)
    if (leaf.size or 0) > ROW_BYTES:
        path = _object_path(copy, leaf)
        _replace_object(path, path.read_bytes())
    verified = _count(monkeypatch)
    with LocalStorage(copy) as storage:
        reachable_objects(storage.objects, roots, reuse_verified=True)
        # Same bytes under a new file identity: hashed again and accepted.
        assert str(leaf.digest) in verified
        verified.clear()
        # The refreshed record is trusted again while the file is unchanged.
        found = reachable_objects(storage.objects, roots, reuse_verified=True)
    assert sorted(verified) == _rows(found)


def test_a_second_run_is_refused_when_the_store_already_holds_one(
    tmp_path: Path,
) -> None:
    """Two starts that pass the directory check together do not leave two runs."""
    from awere.attempt.store import RunStore
    from awere.base.refusal import Refused

    lock = {"format": "awere.lock", "version": 1}
    root = tmp_path / "store"
    with RunStore(root) as first:
        first.claim()
        first.create_run("first", lock)
    with RunStore(root) as second:
        second.claim()
        with pytest.raises(Refused) as caught:
            second.create_run("second", lock)
        assert caught.value.refusals[0].code == "run_exists"
    with RunStore(root, read_only=True) as reader:
        assert reader.run()[0] == "first"


@pytest.mark.parametrize("operation", ["inspect", "open_run", "gc", "export"])
def test_run_operations_refuse_an_unsupported_store_schema(
    operation: str, tmp_path: Path
) -> None:
    """The public operations report the same validity refusal."""
    from awere import runs as runs

    root = tmp_path / "unsupported"
    _older_store(root)
    connection = sqlite3.connect(root / "metadata.sqlite")
    try:
        connection.execute(
            "UPDATE metadata_records SET payload_json = CAST(replace(CAST(payload_json "
            "AS TEXT), 'run-lock', 'lock') AS BLOB) WHERE kind = 'run'"
        )
        connection.commit()
    finally:
        connection.close()
    calls = {
        "inspect": lambda: runs.inspect(root),
        "open_run": lambda: runs.open_run(root),
        "gc": lambda: runs.gc(root),
        "export": lambda: runs.export(root, tmp_path / "out.awere-run"),
    }
    with pytest.raises(Refused) as raised:
        calls[operation]()
    refusal = raised.value.refusal
    assert refusal.code == "version_unsupported"
    assert refusal.refusal_class is RefusalClass.VALIDITY
    assert (
        "this release reads version 1" in refusal.why
        and "read the data with the release that wrote it" in refusal.fix
    )


@pytest.mark.parametrize("operation", ["inspect", "open_run", "gc", "export"])
def test_changed_layout_checksum_is_a_validity_refusal_for_every_reader(
    operation: str, copy: Path, tmp_path: Path
) -> None:
    from awere import runs as runs

    with sqlite3.connect(copy / "metadata.sqlite") as connection:
        connection.execute("UPDATE store_layout SET checksum = ?", ("0" * 64,))
    before = _tree_digests(copy)
    calls = {
        "inspect": lambda: runs.inspect(copy),
        "open_run": lambda: runs.open_run(copy),
        "gc": lambda: runs.gc(copy),
        "export": lambda: runs.export(copy, tmp_path / "out.awere-run"),
    }
    with pytest.raises(Refused) as caught:
        calls[operation]()
    refusal = caught.value.refusal
    assert refusal.code == "store_invalid"
    assert refusal.refusal_class is RefusalClass.VALIDITY
    assert "a development build of AWERE wrote this working store" in refusal.why
    assert refusal.fix == (
        "make the run again with this release, or export it with the build that "
        "wrote it"
    )
    assert _tree_digests(copy) == before


@pytest.mark.parametrize("version", [1, 2])
def test_unknown_record_types_are_not_version_refusals(
    copy: Path, version: int
) -> None:
    from awere.attempt.records import RecordError
    from awere.base.versions import find_version_error

    attempt = _attempt(copy)
    with RunStore(copy) as store:
        store.storage.journal.append(
            JournalStreamId(f"journal:{attempt}"),
            "elsewhere.record",
            FrozenMap(),
            record_version=version,
        )
        with pytest.raises(
            RecordError, match="not a contract 1.0 record type"
        ) as caught:
            list(store.iterate(attempt))
        assert find_version_error(caught.value) is None
