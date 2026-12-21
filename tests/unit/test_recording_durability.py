"""Durability modes (S7 7.7) and bounded framework timing evidence (S7 7.5.1)."""

from __future__ import annotations

import hashlib
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from awere.storage import LocalStorage
from awere.storage.composition.local import ALWAYS_DURABLE_RECORD_TYPES
from awere.storage.objects.store import ROW_BYTES
from awere.values.common import CitedObjectReference, FrozenMap
from awere.values.errors import ObjectIntegrityError, ObjectNotFoundError
from awere.values.recording import ConsistentPrefix, Durability
from awere.values.storage import JournalStreamId

_STREAM = JournalStreamId("journal:durability")


def _append(storage: LocalStorage, record_type: str = "execution_committed") -> None:
    with storage._transaction() as transaction:
        transaction.journal.append(_STREAM, record_type, FrozenMap({"value": 1}))


@pytest.fixture
def fsyncs(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the write-ahead-log flushes of this process."""
    calls: list[int] = []
    real = os.fsync

    def counting(descriptor: int) -> None:
        calls.append(descriptor)
        real(descriptor)

    monkeypatch.setattr(os, "fsync", counting)
    return calls


def _flusher_alive(storage: LocalStorage) -> bool:
    # Only this storage's flusher: another test that leaked a store must not fail this one.
    flusher = storage._flusher
    return flusher is not None and flusher.is_alive()


def test_strict_durability_flushes_every_commit(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability("strict")
        # SQLite only writes; AWERE flushes the write-ahead log explicitly.
        assert (
            storage.sqlite_connection.execute("PRAGMA synchronous").fetchone()[0] == 1
        )
        for count in range(1, 4):
            _append(storage)
            assert storage.unsynced_commits == 0
            assert len(fsyncs) == count
        # Every transaction counts under strict, journal records or not.
        storage.execute_write(lambda: None)
        assert len(fsyncs) == 4
        assert not _flusher_alive(storage)


def test_strict_group_commit_shares_one_flush(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability("strict")
        with storage.group_commit():
            for count in range(1, 6):
                _append(storage)
                assert storage.unsynced_commits == count
            with storage.group_commit():
                _append(storage)
            # Only the outermost group flushes.
            assert storage.unsynced_commits == 6
            assert fsyncs == []
        assert storage.unsynced_commits == 0
        assert len(fsyncs) == 1
        # A mandatory record inside a group is flushed at once, with the
        # commits before it.
        with storage.group_commit():
            _append(storage)
            _append(storage, "run.failed")
            assert storage.unsynced_commits == 0
            assert len(fsyncs) == 2
        assert len(fsyncs) == 2
        # A failing group still flushes what it committed.
        with pytest.raises(RuntimeError), storage.group_commit():
            _append(storage)
            raise RuntimeError("step failed")
        assert storage.unsynced_commits == 0
    with LocalStorage(tmp_path / "store") as storage:
        assert len(storage.journal.read(_STREAM)) == 9


def test_group_commit_does_not_flush_under_consistent_prefix(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(100, 3600.0))
        with storage.group_commit():
            _append(storage)
        assert storage.unsynced_commits == 1
        assert fsyncs == []


def test_consistent_prefix_bounds_unflushed_commits(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(3, 3600.0))
        assert (
            storage.sqlite_connection.execute("PRAGMA synchronous").fetchone()[0] == 1
        )
        assert _flusher_alive(storage)
        observed = []
        for _ in range(7):
            _append(storage)
            observed.append(storage.unsynced_commits)
        # Flushed once three journal commits are pending: never more.
        assert observed == [1, 2, 0, 1, 2, 0, 1]
        assert len(fsyncs) == 2
        # A transaction without journal records counts as well.
        storage.execute_write(lambda: None)
        assert storage.unsynced_commits == 2
    assert not _flusher_alive(storage)


def test_consistent_prefix_flushes_commits_without_journal_records(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    """A metadata-only commit is flushed by `sync`, by `close` while a
    reader keeps the log, and by the delay flusher."""
    from awere.values.storage import MetadataKind, RunId

    storage = LocalStorage(tmp_path / "store")
    storage.configure_durability(ConsistentPrefix(100, 3600.0))
    storage.metadata.create(MetadataKind.RUN, RunId("r1"), FrozenMap({"x": 1}))
    assert storage.unsynced_commits == 1
    storage.sync()
    assert storage.unsynced_commits == 0 and len(fsyncs) == 1
    storage.metadata.create(MetadataKind.RUN, RunId("r2"), FrozenMap({"x": 2}))
    reader = LocalStorage(tmp_path / "store", read_only=True)
    try:
        storage.close()
    finally:
        reader.close()
    assert len(fsyncs) == 2
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(1000, 0.05))
        storage.metadata.create(MetadataKind.RUN, RunId("r3"), FrozenMap({"x": 3}))
        deadline = time.monotonic() + 10
        while storage.unsynced_commits and time.monotonic() < deadline:
            time.sleep(0.005)
        assert storage.unsynced_commits == 0


def test_a_failed_flush_at_close_still_closes_the_store(tmp_path: Path) -> None:
    """A failed flush of the write-ahead log still closes the database."""
    from awere.values.errors import StorageError

    storage = LocalStorage(tmp_path / "store")
    storage.configure_durability(ConsistentPrefix(100, 3600.0))
    _append(storage)
    (tmp_path / "store" / "metadata.sqlite-wal").unlink()
    with pytest.raises(StorageError, match="write-ahead log"):
        storage.close()
    assert storage._closed
    with pytest.raises(sqlite3.ProgrammingError):
        storage._database._conn.execute("SELECT 1")
    storage.close()


def test_a_closed_store_refuses_a_read_snapshot(tmp_path: Path) -> None:
    """A read snapshot needs an open store."""
    from awere.values.errors import TransactionStateError

    storage = LocalStorage(tmp_path / "store")
    storage.close()
    with pytest.raises(TransactionStateError, match="closed"), storage.read_snapshot():
        pass


def test_stored_journal_ranges_are_checked_as_read_checks_them(tmp_path: Path) -> None:
    """`stored` refuses the ranges that `read` refuses."""
    with LocalStorage(tmp_path / "store") as storage:
        _append(storage)
        for start, stop in ((0, 1), (-1, 10), (5, 1)):
            with pytest.raises(ValueError):
                storage.journal.read(_STREAM, start_sequence=start, stop_sequence=stop)
            with pytest.raises(ValueError):
                storage.journal.stored(
                    _STREAM, start_sequence=start, stop_sequence=stop
                )
        assert len(storage.journal.stored(_STREAM, start_sequence=1, stop_sequence=1))


def test_consistent_prefix_flushes_after_max_delay_without_further_commits(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(1000, 0.05))
        started = time.monotonic()
        _append(storage)
        _append(storage)
        deadline = started + 10
        while storage.unsynced_commits and time.monotonic() < deadline:
            time.sleep(0.005)
        # The background flusher ran; nothing else touched the store.
        assert storage.unsynced_commits == 0
        assert time.monotonic() - started >= 0.05
        assert len(fsyncs) == 1
        # A commit that finds the oldest unflushed commit too old flushes inline.
        storage.configure_durability(ConsistentPrefix(1000, 3600.0))
        storage._stop_flusher()  # isolate the inline check from the flusher
        _append(storage)
        storage._oldest_unflushed_ns = time.monotonic_ns() - 3601 * 10**9
        _append(storage)
        assert storage.unsynced_commits == 0
        assert len(fsyncs) == 2


def test_switching_durability_flushes_and_stops_the_flusher(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(100, 3600.0))
        _append(storage)
        assert storage.unsynced_commits == 1
        storage.configure_durability("strict")
        assert storage.unsynced_commits == 0
        assert len(fsyncs) == 1
        assert not _flusher_alive(storage)


@pytest.mark.parametrize("record_type", sorted(ALWAYS_DURABLE_RECORD_TYPES))
def test_consistent_prefix_flushes_mandatory_records_at_once(
    tmp_path: Path, record_type: str
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(100, 3600.0))
        _append(storage)
        assert storage.unsynced_commits == 1
        _append(storage, record_type)
        assert storage.unsynced_commits == 0


def test_explicit_durable_request_and_close_sync(tmp_path: Path) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(100, 3600.0))
        _append(storage)
        # Checkpoint publication and external-operation transitions request this.
        with storage._transaction() as transaction:
            transaction.require_durable()
        assert storage.unsynced_commits == 0
        _append(storage)
        storage.sync()
        assert storage.unsynced_commits == 0
        _append(storage)
    # Reopened, every committed record is present (gap-free prefix).
    with LocalStorage(tmp_path / "store") as storage:
        assert [r.sequence for r in storage.journal.read(_STREAM)] == [1, 2, 3]


_OWNER = """
import sys
from pathlib import Path
from awere.values.common import FrozenMap
from awere.values.recording import ConsistentPrefix
from awere.values.storage import JournalStreamId
from awere.storage import LocalStorage
from awere.storage.composition.local import ALWAYS_DURABLE_RECORD_TYPES

storage = LocalStorage(Path(sys.argv[1]))
storage.configure_durability(ConsistentPrefix(1_000_000, 3600.0))
stream = JournalStreamId("journal:durability")
for value in range(1, 1_000_000):
    with storage._transaction() as transaction:
        record = transaction.journal.append(
            stream, "execution_committed",
            FrozenMap({"value": value}),
        )
    # Delivery: the commit's output leaves this process only after COMMIT.
    print(record.sequence, storage.unsynced_commits, flush=True)
"""


def test_consistent_prefix_owner_crash_loses_no_delivered_commit(
    tmp_path: Path,
) -> None:
    """SIGKILL the owning process right after a delivery; reopen; nothing lost.

    Nothing is flushed during the run, so the records survive only because
    each commit was handed to the operating system before its delivery. A
    machine crash (power, kernel) cannot be simulated here.
    """
    process = subprocess.Popen(
        (sys.executable, "-c", _OWNER, str(tmp_path / "store")),
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    delivered: list[tuple[int, int]] = []
    try:
        for line in process.stdout:
            sequence, unsynced = map(int, line.split())
            delivered.append((sequence, unsynced))
            if len(delivered) == 200:
                process.send_signal(signal.SIGKILL)
                break
    finally:
        process.kill()
        process.wait()
    assert process.returncode == -signal.SIGKILL
    # The run never flushed: every delivered commit was still unflushed.
    assert all(sequence == unsynced for sequence, unsynced in delivered)
    with LocalStorage(tmp_path / "store") as storage:
        recorded = [r.sequence for r in storage.journal.read(_STREAM)]
    assert recorded[: len(delivered)] == [sequence for sequence, _ in delivered]
    assert recorded == list(range(1, len(recorded) + 1))


def test_a_missing_write_ahead_log_is_an_error_not_a_synced_commit(
    tmp_path: Path,
) -> None:
    """An unlinked log must not be reported as flushed."""
    from awere.values.errors import StorageError

    storage = LocalStorage(tmp_path / "store")
    try:
        storage.configure_durability("strict")
        _append(storage)
        (tmp_path / "store" / "metadata.sqlite-wal").unlink()
        with pytest.raises(StorageError, match="write-ahead log"):
            _append(storage)
        assert storage.unsynced_commits == 1
    finally:
        storage._flusher_stopping = True
        storage._database.close()


# Objects (S7 7.7): an object of at most 1 MiB is a row, written in the next
# commit of the store, before its `COMMIT`; a larger one is fsynced, and the
# objects directory after its link, before `put` returns.


@pytest.fixture
def synced(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The paths fsynced by this process, in order (a directory ends with '/')."""
    calls: list[str] = []
    real = os.fsync

    def recording(descriptor: int) -> None:
        path = os.readlink(f"/proc/self/fd/{descriptor}")
        real(descriptor)
        calls.append(path + "/" if os.path.isdir(path) else path)

    monkeypatch.setattr(os, "fsync", recording)
    return calls


_LARGE = bytes(ROW_BYTES + 1)


def _put_and_cite(storage: LocalStorage, data: bytes) -> CitedObjectReference:
    """Publish one object and commit a record that cites it."""
    reference = storage.objects.put(data)
    with storage._transaction() as transaction:
        transaction.journal.append(
            _STREAM, "execution_committed", FrozenMap({"object": reference.digest})
        )
    return reference


def _rows(root: Path) -> int:
    """The committed rows, as another reader of the store sees them."""
    connection = sqlite3.connect(f"file:{root / 'metadata.sqlite'}?mode=ro", uri=True)
    try:
        return connection.execute("SELECT count(*) FROM objects").fetchone()[0]
    finally:
        connection.close()


def _wal_syncs(synced: list[str]) -> list[int]:
    return [i for i, p in enumerate(synced) if p.endswith("-wal")]


def test_a_row_is_written_in_the_commit_that_cites_it(
    tmp_path: Path, synced: list[str]
) -> None:
    root = tmp_path / "store"
    with LocalStorage(root) as storage:
        storage.configure_durability(ConsistentPrefix(3, 3600.0))
        del synced[:]
        reference = storage.objects.put(b"a row")
        assert storage.objects.pending_rows == 1 and _rows(root) == 0
        assert storage.objects.get(reference) == b"a row"  # held, though pending
        _put_and_cite(storage, b"another row")
        assert storage.objects.pending_rows == 0 and _rows(root) == 2
        # No object is fsynced, and the log only when the window closes.
        assert synced == []
        _put_and_cite(storage, b"a third")
        _put_and_cite(storage, b"a fourth")
        assert [p for p in synced if not p.endswith("-wal")] == []
        assert len(_wal_syncs(synced)) == 1


def test_strict_group_commit_shares_one_log_flush_and_syncs_no_row(
    tmp_path: Path, synced: list[str]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability("strict")
        del synced[:]
        with storage.group_commit():
            for number in range(5):
                _put_and_cite(storage, b"grouped %d" % number)
            assert synced == []
        assert len(synced) == 1 and _wal_syncs(synced) == [0]


def test_a_large_object_is_on_disk_before_put_returns(
    tmp_path: Path, synced: list[str]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(100, 3600.0))
        del synced[:]
        reference = storage.objects.put(_LARGE)
        # The file under its temporary name, then the directory after the link.
        assert len(synced) == 2 and synced[1].endswith("/objects/")
        assert storage.objects.pending_rows == 0
        del synced[:]
        assert storage.objects.put(_LARGE) == reference
        # Reused: its file and name are confirmed before it is returned again.
        assert len(synced) == 2 and synced[1].endswith("/objects/")


def test_rows_outlive_a_rollback_and_close_commits_what_is_pending(
    tmp_path: Path,
) -> None:
    root = tmp_path / "store"
    storage = LocalStorage(root)
    with storage._transaction() as transaction:
        reference = transaction.objects.put(b"put in a rolled-back transaction")
        transaction.rollback()
    assert storage.objects.pending_rows == 1 and _rows(root) == 0
    late = storage.objects.put(b"put after the last commit")
    storage.close()
    assert _rows(root) == 2
    with LocalStorage(root, read_only=True) as reader:
        assert reader.objects.get(reference) == b"put in a rolled-back transaction"
        assert reader.objects.get(late) == b"put after the last commit"


def test_a_spill_waits_for_a_long_record_transaction_without_timing_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that spills waits for the owner's open transaction, however long
    it lasts (beyond SQLite's busy timeout here); a put inside that transaction
    never spills, so the owner never waits for itself."""
    import threading

    from awere.storage.backend import sqlite as backend
    from awere.storage.objects import store

    monkeypatch.setattr(backend, "BUSY_TIMEOUT_MS", 100)
    monkeypatch.setattr(store, "_SPILL_BYTES", 10)
    root = tmp_path / "store"
    with LocalStorage(root) as storage:
        storage.configure_durability("strict")
        spilled = threading.Event()
        failures: list[BaseException] = []

        def worker() -> None:
            try:
                storage.objects.put(b"put by a worker past the bound")
            except BaseException as error:  # noqa: BLE001 - reported below
                failures.append(error)
            spilled.set()

        with storage._transaction() as transaction:
            for number in range(3):
                transaction.objects.put(b"put by the owner past the bound %d" % number)
            thread = threading.Thread(target=worker)
            thread.start()
            # The worker waits while the transaction lasts, past the busy timeout.
            assert not spilled.wait(0.5)
            transaction.journal.append(_STREAM, "execution_committed", FrozenMap({}))
        thread.join(10)
        assert spilled.is_set() and failures == []
        assert storage.objects.pending_rows == 0 and _rows(root) == 4


class _PowerLoss:
    """What a power loss at a given moment leaves on disk, assuming the worst.

    The write-ahead log keeps any prefix of the frames SQLite has written: every
    frame written may be on disk (its automatic checkpoint or the kernel's
    writeback may have put it there before any flush of the store), and any
    later one lost. A file's bytes are on disk only if its inode was fsynced,
    and its name only if the objects directory was fsynced after the link; a
    name without its bytes is an empty file (what a file system that allocates
    late leaves).
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        import itertools
        import threading

        self._root = root
        self._clock = itertools.count()
        self._lock = threading.Lock()
        self._linked: dict[str, tuple[int, int]] = {}
        self._synced_inodes: set[int] = set()
        self._directory_syncs: list[tuple[int, int]] = []
        real_fsync, real_link, real_replace = os.fsync, os.link, os.replace

        def fsync(descriptor: int) -> None:
            status = os.fstat(descriptor)
            started = next(self._clock)
            real_fsync(descriptor)
            with self._lock:
                if stat.S_ISDIR(status.st_mode):
                    self._directory_syncs.append((status.st_ino, started))
                else:
                    self._synced_inodes.add(status.st_ino)

        # The object store links and replaces with two paths.
        def link(source: Path, target: Path) -> None:
            real_link(source, target)
            self._published(Path(target))

        def replace(source: Path, target: Path) -> None:
            real_replace(source, target)
            self._published(Path(target))

        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(os, "link", link)
        monkeypatch.setattr(os, "replace", replace)

    def _published(self, path: Path) -> None:
        if path.parent.name == "objects":
            tick = next(self._clock)
            with self._lock:
                self._linked[path.name] = (path.stat().st_ino, tick)

    def crash(self, image: Path) -> list[Path]:
        """The disk images a power loss now may leave: one per prefix of the log."""
        objects = self._root / "objects"
        directory = objects.stat().st_ino
        files: dict[str, bytes] = {}
        with self._lock:
            for name, (inode, linked) in self._linked.items():
                if not any(
                    synced_inode == directory and started > linked
                    for synced_inode, started in self._directory_syncs
                ):
                    continue  # the name is not on disk
                files[name] = (
                    (objects / name).read_bytes()
                    if inode in self._synced_inodes
                    else b""
                )
        database = (self._root / "metadata.sqlite").read_bytes()
        wal_path = self._root / "metadata.sqlite-wal"
        wal = wal_path.read_bytes() if wal_path.exists() else b""
        frame = 24 + 4096
        cuts = sorted(
            {0, len(wal)}
            | set(range(32, len(wal) + 1, frame))
            | {cut + 100 for cut in range(32, len(wal) - 100, frame)}
        )
        images = []
        for cut in cuts:
            target = image / f"wal-{cut}"
            (target / "objects").mkdir(parents=True)
            (target / "temporary").mkdir()
            (target / "metadata.sqlite").write_bytes(database)
            if cut:
                (target / "metadata.sqlite-wal").write_bytes(wal[:cut])
            for name, data in files.items():
                (target / "objects" / name).write_bytes(data)
            images.append(target)
        return images


def _leave_unsynced(root: Path, data: bytes) -> None:
    """Publish `data` as a writer that died before syncing it would have left it."""
    temporary = root / "temporary" / "left-by-a-dead-writer"
    temporary.write_bytes(data)
    os.link(
        temporary, root / "objects" / ("sha256-" + hashlib.sha256(data).hexdigest())
    )
    temporary.unlink()


def _cited_objects_after_power_loss(image: Path) -> tuple[int, list[str]]:
    """Recover the image; return its records and those whose object is not intact."""
    broken: list[str] = []
    with LocalStorage(image) as storage:
        records = storage.journal.read(_STREAM)
        for record in records:
            if "object" not in record.payload:
                continue
            digest = str(record.payload["object"])
            size = int(str(record.payload["size"]))
            reference = CitedObjectReference(
                "awere-object", digest, digest=digest, size=size
            )
            try:
                storage.objects.verify(reference)
            except (ObjectIntegrityError, ObjectNotFoundError):
                broken.append("row" if size <= ROW_BYTES else "file")
    return len(records), broken


_KILLED_WRITER = """
import sys, time
from pathlib import Path
from awere.values.common import FrozenMap
from awere.values.storage import JournalStreamId
from awere.storage import LocalStorage

storage = LocalStorage(Path(sys.argv[1]))
with storage._transaction() as transaction:
    transaction.journal.append(
        JournalStreamId("journal:killed"), "execution_committed", FrozenMap({})
    )
print("committed", flush=True)
time.sleep(60)
"""


def _kill_a_writer(root: Path) -> None:
    """Leave `root` as a writer killed with the store open leaves it."""
    process = subprocess.Popen(
        (sys.executable, "-c", _KILLED_WRITER, str(root)),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline() == "committed\n"
    finally:
        process.kill()
        process.wait()
    assert (root / "metadata.sqlite-wal").exists()


def _power_loss_data(number: int) -> bytes:
    """A row for an even number, a file for an odd one."""
    return b"%d:" % number + bytes(4096 * number + (ROW_BYTES if number % 2 else 0))


def _power_loss_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, durability: Durability
) -> list[tuple[int, list[str]]]:
    """Commit records citing objects; image every log prefix after every COMMIT.

    The store was left open by a writer that was killed; it also left a file it
    never synced, which this writer's `put` finds and returns.
    """
    root = tmp_path / "store"
    _kill_a_writer(root)
    model = _PowerLoss(monkeypatch, root)
    _leave_unsynced(root, _power_loss_data(7))
    images: list[Path] = []
    with LocalStorage(root) as storage:
        storage.configure_durability(durability)
        committed = storage._committed

        def crash_then_continue(*, sqlite_synced: bool = False) -> None:
            # COMMIT returned: its frames are with the operating system; under
            # strict, the flush that acknowledges it has not run yet.
            images.extend(model.crash(tmp_path / f"image-{len(images)}"))
            committed(sqlite_synced=sqlite_synced)

        setattr(storage, "_committed", crash_then_continue)
        for number in range(9):
            data = _power_loss_data(number)
            with storage._transaction() as transaction:
                if number % 3 == 0:
                    reference = storage.objects.put(data)  # before the transaction
                elif number % 3 == 1:
                    reference = transaction.objects.put(data)  # inside it
                payload: dict[str, object] = {"number": number}
                if number % 3 != 2:
                    payload |= {"object": reference.digest, "size": len(data)}
                transaction.journal.append(
                    _STREAM, "execution_committed", FrozenMap(payload)
                )
            if number == 4:
                storage.objects.put(b"published, never cited")
    return [_cited_objects_after_power_loss(image) for image in images]


@pytest.mark.parametrize(
    "durability", ["strict", ConsistentPrefix(1000, 3600.0)], ids=str
)
def test_no_record_that_survives_a_power_loss_cites_a_lost_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, durability: Durability
) -> None:
    """Every prefix of the log, after every commit: no record without its object."""
    images = _power_loss_run(tmp_path, monkeypatch, durability)
    assert {records for records, _ in images} == set(range(10))
    assert [broken for _, broken in images] == [[]] * len(images)


def test_the_power_loss_model_finds_records_whose_objects_were_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: with rows left out of the commits and files left unsynced, the
    model sees the lost objects of both kinds."""
    from awere.storage.objects.store import LocalObjectStore

    monkeypatch.setattr(LocalObjectStore, "stage", lambda self, connection: {})
    monkeypatch.setattr(
        LocalObjectStore, "_fsync_file", staticmethod(lambda path: None)
    )
    images = _power_loss_run(tmp_path, monkeypatch, ConsistentPrefix(1000, 3600.0))
    assert {kind for _, broken in images for kind in broken} == {"row", "file"}


def test_a_writer_that_opens_a_store_left_open_confirms_a_large_object_it_reuses(
    tmp_path: Path, synced: list[str]
) -> None:
    root = tmp_path / "store"
    _kill_a_writer(root)
    _leave_unsynced(root, _LARGE)
    with LocalStorage(root) as storage:
        del synced[:]
        storage.objects.put(_LARGE)
        assert synced[-1].endswith("/objects/") and len(synced) == 2


def test_put_replaces_an_object_a_machine_crash_left_incomplete(
    tmp_path: Path,
) -> None:
    """A file named by its digest but empty (published, never synced) is rewritten."""
    with LocalStorage(tmp_path / "store") as storage:
        reference = storage.objects.put(_LARGE)
        path = (
            storage._root
            / "objects"
            / ("sha256-" + reference.locator.removeprefix("sha256:"))
        )
        path.write_bytes(b"")
        with pytest.raises(ObjectIntegrityError):
            storage.objects.verify(reference)
        assert storage.objects.put(_LARGE) == reference
        assert storage.objects.get(reference) == _LARGE


_OBJECT_OWNER = """
import sys, time
from pathlib import Path
from awere.values.common import FrozenMap
from awere.values.recording import ConsistentPrefix
from awere.values.storage import JournalStreamId
from awere.storage import LocalStorage

storage = LocalStorage(Path(sys.argv[1]))
storage.configure_durability(ConsistentPrefix(1_000_000, 3600.0))
stream = JournalStreamId("journal:durability")
for value in range(1, 1_000_000):
    reference = storage.objects.put(b"%d:" % value + bytes(value % 4096))
    with storage._transaction() as transaction:
        record = transaction.journal.append(
            stream, "execution_committed",
            FrozenMap({"value": value, "object": reference.digest}),
        )
    if value % 50 == 0:
        # A WAL checkpoint the kill may interrupt.
        storage.sqlite_connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
    print(record.sequence, storage.unsynced_commits, flush=True)
    if sys.argv[2] == "put" and value == 100:
        storage.objects.put(b"put, never cited")
        print("put", flush=True)
        time.sleep(60)
"""


@pytest.mark.parametrize("moment", ["commit", "put"])
def test_a_killed_writer_loses_no_delivered_commit_or_the_objects_it_cites(
    tmp_path: Path, moment: str
) -> None:
    """SIGKILL a writer whose records were never flushed: after a commit (now and
    then during a WAL checkpoint), or after a put that no commit followed.

    Every delivered commit's record and the row it cites survive the kill,
    because both were in one commit handed to the operating system before the
    delivery; the uncited row is lost with the process. The power-loss model
    above covers a machine crash.
    """
    process = subprocess.Popen(
        (sys.executable, "-c", _OBJECT_OWNER, str(tmp_path / "store"), moment),
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    delivered: list[tuple[int, int]] = []
    try:
        for line in process.stdout:
            if line == "put\n":
                break
            sequence, unsynced = map(int, line.split())
            delivered.append((sequence, unsynced))
            if len(delivered) == 237:
                break
        process.send_signal(signal.SIGKILL)
    finally:
        process.kill()
        process.wait()
    assert process.returncode == -signal.SIGKILL
    assert all(sequence == unsynced for sequence, unsynced in delivered)
    root = tmp_path / "store"
    with LocalStorage(root) as storage:
        records = storage.journal.read(_STREAM)
        assert [r.sequence for r in records][: len(delivered)] == [
            sequence for sequence, _ in delivered
        ]
        for record in records:
            digest = str(record.payload["object"])
            value = int(str(record.payload["value"]))
            reference = CitedObjectReference(
                "awere-object",
                digest,
                digest=digest,
                size=len(b"%d:" % value) + value % 4096,
            )
            assert storage.objects.get(reference) == b"%d:" % value + bytes(
                value % 4096
            )
        assert _rows(root) == len(records)


def test_a_failed_object_sync_fails_the_put_and_nothing_cites_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    from awere.storage.objects.store import LocalObjectStore

    def failing(path: Path) -> None:
        raise OSError(errno.EIO, "injected", str(path))

    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability("strict")
        monkeypatch.setattr(LocalObjectStore, "_fsync_directory", staticmethod(failing))
        with pytest.raises(OSError, match="injected"):
            storage.objects.put(_LARGE)
        monkeypatch.undo()
        # A later put of the same bytes confirms the file before returning it.
        reference = _put_and_cite(storage, _LARGE)
        assert storage.objects.get(reference) == _LARGE


_STREAMED_BODY = """
import os, sys, time
from pathlib import Path
from awere.attempt.bodies import NetworkBodies
from awere.values.common import FrozenMap
from awere.values.recording import ConsistentPrefix
from awere.values.storage import JournalStreamId
from awere.storage import LocalStorage

storage = LocalStorage(Path(sys.argv[1]))
storage.configure_durability(ConsistentPrefix(64, 1.0))
stream = JournalStreamId("journal:durability")
bodies = NetworkBodies(storage.objects, full=True)
spool = bodies.spool()
for number in range(3):
    segment = b"segment %d;" % number * 100
    spool.write(segment)
    spool.sync()  # durable before its record, as a segment is
    with storage._transaction() as transaction:
        transaction.require_durable()
        transaction.journal.append(
            stream, "execution_committed", FrozenMap({"segment": number})
        )
reference = spool.commit()  # the paid response has ended
print(reference["digest"], reference["size"], flush=True)
if sys.argv[2] == "settled":
    with storage._transaction() as transaction:
        transaction.journal.append(
            stream, "execution_committed", FrozenMap({"body": dict(reference)})
        )
    print("settled", flush=True)
time.sleep(60)
"""


@pytest.mark.parametrize("moment", ["ended", "settled"])
def test_a_crash_after_a_streamed_body_ends_loses_nothing_recovery_reads(
    tmp_path: Path, moment: str
) -> None:
    """S7 7.7.1: a crash between the end of a streamed response and the record that
    cites its body. Recovery reads the committed records and the bodies they cite,
    never the spool: the segment records survive, and the body is held exactly when a
    committed record cites it (uncited, it went with the process, as the bytes of an
    unfinished spool always did)."""
    root = tmp_path / "store"
    process = subprocess.Popen(
        (sys.executable, "-c", _STREAMED_BODY, str(root), moment),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        digest, size = process.stdout.readline().split()
        if moment == "settled":
            assert process.stdout.readline() == "settled\n"
    finally:
        process.kill()
        process.wait()
    body = CitedObjectReference("awere-object", digest, digest=digest, size=int(size))
    with LocalStorage(root) as storage:
        records = storage.journal.read(_STREAM)
        assert [r.payload.get("segment") for r in records[:3]] == [0, 1, 2]
        cited = [r.payload["body"] for r in records if "body" in r.payload]
        assert storage.objects.has(body) is bool(cited)
        assert list((root / "temporary").iterdir()) == []
        if cited:
            assert storage.objects.get(body) == b"".join(
                b"segment %d;" % number * 100 for number in range(3)
            )


def test_checkpoint_publication_commits_with_sqlite_full_sync(tmp_path, monkeypatch):
    from awere.attempt.records import Record
    from awere.attempt.store import RunStore

    with RunStore(tmp_path) as store:
        storage = store.storage
        storage.configure_durability(ConsistentPrefix(100, 3600.0))
        flush = storage._committed
        with LocalStorage(tmp_path, read_only=True) as reader:

            def at_commit(*, sqlite_synced):
                assert (
                    reader.sqlite_connection.execute(
                        "SELECT record_type FROM journal_records"
                    ).fetchone()[0]
                    == "run.checkpoint_published"
                )
                assert (
                    storage.sqlite_connection.execute("PRAGMA synchronous").fetchone()[
                        0
                    ]
                    == 2
                )
                flush(sqlite_synced=sqlite_synced)

            monkeypatch.setattr(storage, "_committed", at_commit)
            store.append("attempt-1", [Record("run.checkpoint_published", {})])
        assert (
            storage.sqlite_connection.execute("PRAGMA synchronous").fetchone()[0] == 1
        )
        assert storage.unsynced_commits == 0
