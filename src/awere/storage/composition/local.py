"""Local SQLite and content-addressed storage (Architecture §9)."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from awere.storage.backend.sqlite import (
    SQLiteDatabase,
    preflight_read_write_open,
)
from awere.storage.objects.store import LocalObjectStore
from awere.storage.repositories.history_index import index_record
from awere.storage.repositories.journal import LocalJournalStore
from awere.storage.repositories.metadata import LocalMetadataStore
from awere.values.errors import StorageError, TransactionStateError
from awere.values.recording import ConsistentPrefix, Durability
from awere.values.storage import (
    JournalRecord,
    JournalStore,
    MetadataStore,
    ObjectStore,
)


class StorageTransaction(Protocol):
    """Caller-held standard store views valid only inside their context."""

    @property
    def metadata(self) -> MetadataStore:
        """Transaction-bound administrative metadata view."""
        ...

    @property
    def journal(self) -> JournalStore:
        """Transaction-bound append-only journal view."""
        ...

    @property
    def objects(self) -> ObjectStore:
        """Immutable object store; what is put outlives a rollback."""
        ...

    def execute_write[T](self, operation: Callable[[], T]) -> T:
        """Execute one mutation inside the already-open transaction."""
        ...

    def rollback(self) -> None:
        """Roll back the transaction and reject subsequent operations."""
        ...


# Records made durable at once even under consistent-prefix durability (S7 7.7):
# failure and retry records, the hold timeout, checkpoint publication and the end
# of an attempt (`awere.attempt.records.DURABLE_RECORD_TYPES`).
ALWAYS_DURABLE_RECORD_TYPES = frozenset(
    {
        "run.attempt_ended",
        "run.attempt_started",
        "run.checkpoint_published",
        "run.failed",
        "run.held",
        "run.hold_expired",
        "run.initialized",
        "run.retried",
        "run.ended",
        "run.stopped",
    }
)


def _journal_appended(
    owner: LocalStorage | LocalTransaction, record: JournalRecord
) -> None:
    index_record(owner, record)
    storage = owner._storage if isinstance(owner, LocalTransaction) else owner
    if record.record_type in ALWAYS_DURABLE_RECORD_TYPES:
        storage._durable_requested = True


class LocalStorage:
    """One local database/object root and its metadata and journal views."""

    def __init__(
        self,
        storage_root: Path,
        *,
        read_only: bool = False,
    ) -> None:
        if not isinstance(storage_root, Path):
            raise TypeError("storage root must be a pathlib.Path")
        if type(read_only) is not bool:
            raise TypeError("storage read-only mode must be boolean")
        if read_only:
            if not storage_root.is_dir():
                raise ValueError("read-only storage root must be an existing directory")
        else:
            if storage_root.is_dir():
                # Refuse an existing database read-only before hardening or
                # populating its root, so a refused open changes nothing.
                preflight_read_write_open(storage_root)
            storage_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not storage_root.is_dir():
            raise ValueError("storage root must be a directory")
        self._root = storage_root.resolve(strict=True)
        self._read_only = read_only
        if not read_only:
            try:
                self._root.chmod(0o700)
            except OSError:
                pass
        self._database = SQLiteDatabase(self._root, read_only=read_only)
        try:
            self.objects = LocalObjectStore(self._root, read_only=read_only, owned=True)
        except BaseException:
            self._database.close()
            raise
        self.metadata = LocalMetadataStore(self)
        self.journal = LocalJournalStore(self)
        self._active_transaction = False
        self._closed = False
        # None until configured: SQLite syncs every commit itself (S7 7.7).
        self._durability: Durability | None = None
        self._durable_requested = False
        # Strict group commit: transactions committed inside `group_commit`
        # share the flush at its end.
        self._grouping = False
        # Transactions written to the operating system and flushed to disk,
        # counted under `_sync_condition`, which the delay flusher shares.
        self._sync_condition = threading.Condition()
        self._written_commits = 0
        self._flushed_commits = 0
        self._oldest_unflushed_ns: int | None = None
        self._flusher: threading.Thread | None = None
        self._flusher_stopping = False
        # Serializes flushes. A commit does not take it: its rows are in its
        # own commit, so it may join the log while a flush runs.
        self._flush_lock = threading.Lock()
        # Receives framework timing spans of journal reads and durable writes.
        self.timing_observer: Callable[[str, int], None] | None = None

    def configure_durability(self, durability: Durability) -> None:
        """Select when committed transactions reach the disk (S7 7.7).

        Every commit is written to the operating system before `COMMIT`
        returns, so a crash of this process loses nothing under either mode;
        the modes differ in when the write-ahead log is flushed to disk.
        `strict` flushes at each commit, or once at the end of a
        `group_commit` for every transaction committed inside it.
        `ConsistentPrefix` flushes once `max_commits` transactions
        are unflushed or the oldest is `max_delay` seconds old; a background
        flusher enforces the delay when no further commit arrives. Checkpoint
        publication, external-operation transitions and the records in
        `ALWAYS_DURABLE_RECORD_TYPES` are flushed at once under both modes.
        SQLite's write-ahead log keeps a gap-free prefix of commits after a
        machine crash. The rows of the objects a commit may cite are in that
        commit or an earlier one, so no commit that survives a machine crash
        cites a row that did not; larger objects are on disk before `put`
        returns.
        """
        self.require_open()
        if self._active_transaction:
            raise TransactionStateError("durability changes outside transactions")
        if durability == self._durability:
            return
        self.sync()
        self._stop_flusher()
        # The write-ahead log is flushed explicitly by `sync` under both modes.
        self.sqlite_connection.execute("PRAGMA synchronous = NORMAL")
        self._durability = durability
        if isinstance(durability, ConsistentPrefix) and not self._read_only:
            self._flusher_stopping = False
            self._flusher = threading.Thread(
                target=self._flush_after_delay,
                args=(durability.max_delay,),
                name="awere-durability-flush",
                daemon=True,
            )
            self._flusher.start()

    @property
    def unsynced_commits(self) -> int:
        """Transactions committed to the operating system but not yet flushed."""
        with self._sync_condition:
            return self._written_commits - self._flushed_commits

    def sync(self) -> None:
        """Flush every committed transaction to disk now."""
        self._flush()

    def _flush(self) -> bool:
        """Flush committed transactions; return whether any was unflushed.

        Safe to call from the delay flusher thread: it touches only the
        write-ahead-log file and the commit counters, never the connection.
        """
        self.require_open()
        with self._flush_lock:
            return self._flush_locked()

    def _flush_locked(self) -> bool:
        with self._sync_condition:
            target = self._written_commits
            if target == self._flushed_commits:
                return False
            started = time.monotonic_ns()
        if not self._read_only:
            wal = self._database.path.with_name(self._database.path.name + "-wal")
            try:
                descriptor = os.open(wal, os.O_RDONLY)
            except FileNotFoundError:
                # The log of an open write connection always exists; one that is
                # gone was unlinked, and what it held is not durable.
                raise StorageError(
                    "the write-ahead log of the store is missing; commits since the "
                    "last flush are not durable"
                ) from None
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        with self._sync_condition:
            self._flushed_commits = max(self._flushed_commits, target)
            if self._flushed_commits == self._written_commits:
                self._oldest_unflushed_ns = None
            elif self._flushed_commits == target:
                # Later commits were written after this flush began.
                self._oldest_unflushed_ns = started
        return True

    @contextmanager
    def group_commit(self) -> Iterator[None]:
        """Share one strict flush among the transactions committed inside.

        Under `strict` durability, transactions committed inside the context
        are flushed together when it exits instead of one by one; nothing that
        depends on them may leave the process before then. Group commit never
        delays a commit: the caller groups only commits that are ready
        together. Requested durable transactions are still flushed at once.
        Under other modes the context changes nothing. Contexts may nest; the
        outermost one flushes, and its flush is timed as a durable write.
        """
        self.require_open()
        outer = not self._grouping
        self._grouping = True
        try:
            yield
        finally:
            if outer:
                self._grouping = False
                if self._durability == "strict" and not self._closed:
                    started = time.monotonic_ns()
                    if self._flush():
                        self.observe("durable_write", time.monotonic_ns() - started)

    def require_durable(self) -> None:
        """Make the current or next transaction durable at its commit."""
        self._durable_requested = True

    def observe(self, layer: str, duration_ns: int) -> None:
        observer = self.timing_observer
        if observer is not None:
            observer(layer, duration_ns)

    def _committed(self, *, sqlite_synced: bool = False) -> None:
        durable = self._durable_requested
        self._durable_requested = False
        durability = self._durability
        if durability is None:
            return
        if sqlite_synced:
            with self._sync_condition:
                self._written_commits += 1
                self._flushed_commits = self._written_commits
                self._oldest_unflushed_ns = None
            return
        if durability == "strict":
            with self._sync_condition:
                self._written_commits += 1
            if durable or not self._grouping:
                self.sync()
            return
        assert isinstance(durability, ConsistentPrefix)
        # Every commit is in the window, journal records or not: a commit of metadata
        # alone reaches the disk within it too.
        now = time.monotonic_ns()
        with self._sync_condition:
            self._written_commits += 1
            unflushed = self._written_commits - self._flushed_commits
            oldest = self._oldest_unflushed_ns
            if oldest is None:
                self._oldest_unflushed_ns = oldest = now
                self._sync_condition.notify()
        if (
            durable
            or unflushed >= durability.max_commits
            or now - oldest >= durability.max_delay * 1_000_000_000
        ):
            self.sync()

    def _flush_after_delay(self, max_delay: float) -> None:
        """Flush commits that stay unflushed for `max_delay` seconds."""
        delay_ns = int(max_delay * 1_000_000_000)
        while True:
            with self._sync_condition:
                while not self._flusher_stopping:
                    oldest = self._oldest_unflushed_ns
                    if oldest is None:
                        self._sync_condition.wait()
                        continue
                    remaining = oldest + delay_ns - time.monotonic_ns()
                    if remaining <= 0:
                        break
                    self._sync_condition.wait(
                        min(remaining / 1_000_000_000, threading.TIMEOUT_MAX)
                    )
                if self._flusher_stopping:
                    return
            try:
                self._flush()
            except BaseException:
                # The next commit or close flushes; never fail outside a caller.
                with self._sync_condition:
                    if not self._flusher_stopping:
                        self._sync_condition.wait(max_delay)

    def _stop_flusher(self) -> None:
        flusher = self._flusher
        if flusher is None:
            return
        with self._sync_condition:
            self._flusher_stopping = True
            self._sync_condition.notify_all()
        flusher.join()
        self._flusher = None

    @property
    def layout_version(self) -> int:
        """Validated local store layout version."""
        self.require_open()
        return self._database.layout_version

    @property
    def root(self) -> Path:
        """Absolute caller-owned storage root for subordinate local namespaces."""
        return self._root

    @property
    def read_only(self) -> bool:
        """Whether this aggregate structurally rejects every mutation path."""
        return self._read_only

    @property
    def sqlite_connection(self) -> sqlite3.Connection:
        return self._database.connection

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """Hold one read transaction: every read inside sees the same store state."""
        self.require_open()
        try:
            connection = self.sqlite_connection
            connection.execute("BEGIN")
            try:
                yield
            finally:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
        except sqlite3.DatabaseError as error:
            raise StorageError(
                f"working-store snapshot cannot be read: {error}"
            ) from error

    @contextmanager
    def transaction(self, *, durable: bool = False) -> Iterator[StorageTransaction]:
        """Open a transaction, optionally syncing before publication to readers."""
        with (
            self.objects.verification_scope(),
            self._transaction(durable=durable) as transaction,
        ):
            yield transaction

    @contextmanager
    def _transaction(self, *, durable: bool = False) -> Iterator[LocalTransaction]:
        """Open one concrete transaction for framework-internal atomic commits."""
        self.require_open()
        if self._read_only:
            raise TransactionStateError("read-only local storage rejects transactions")
        if self._active_transaction:
            raise TransactionStateError("nested local write transactions are disabled")
        self._active_transaction = True
        transaction = LocalTransaction(self)
        sqlite_synced = durable and self._durability is not None
        try:
            with self.objects.writing():
                if sqlite_synced:
                    # SQLite syncs the WAL before publishing the commit to readers.
                    self.sqlite_connection.execute("PRAGMA synchronous = FULL")
                self.sqlite_connection.execute("BEGIN IMMEDIATE")
                yield transaction
                if not transaction._rolled_back:
                    started = time.monotonic_ns()
                    # Every row put before this commit is in it, so a record
                    # never reaches the log before an object it cites (S7 7.7).
                    rows = self.objects.stage(self.sqlite_connection)
                    self.sqlite_connection.execute("COMMIT")
                    self.objects.forget(rows)
                    self._committed(sqlite_synced=sqlite_synced)
                    self.observe("durable_write", time.monotonic_ns() - started)
        except BaseException:
            self._durable_requested = False
            if self.sqlite_connection.in_transaction:
                self.sqlite_connection.execute("ROLLBACK")
            raise
        finally:
            transaction.journal.clear_cache()
            transaction._closed = True
            self._active_transaction = False
            if sqlite_synced:
                self.sqlite_connection.execute("PRAGMA synchronous = NORMAL")

    def execute_write[T](self, operation: Callable[[], T]) -> T:
        """Run one store mutation in its own transaction."""
        self.require_open()
        if self._read_only:
            raise TransactionStateError("read-only local storage rejects writes")
        if self._active_transaction:
            raise TransactionStateError(
                "use transaction-bound store views inside an explicit transaction"
            )
        with self.transaction() as transaction:
            return transaction.execute_write(operation)

    def require_open(self) -> None:
        """Reject access after deterministic closure."""
        if self._closed:
            raise TransactionStateError("local storage is closed")

    def journal_appended(self, record: JournalRecord) -> None:
        _journal_appended(self, record)

    def close(self) -> None:
        """Close the local database when no transaction is active."""
        if self._closed:
            return
        if self._active_transaction:
            raise TransactionStateError("cannot close storage during a transaction")
        self._stop_flusher()
        try:
            if self.objects.pending_rows and not self._read_only:
                # Rows no record cited yet, kept for a later use of the store.
                with self._transaction():
                    pass
            self.sync()
        finally:
            self.objects.close()
            self._database.close()
            self.journal.clear_cache()
            self._closed = True

    def __enter__(self) -> LocalStorage:
        self.require_open()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class LocalTransaction:
    """Transaction-bound views; operations commit or roll back as one unit."""

    def __init__(self, storage: LocalStorage) -> None:
        self._storage = storage
        self._closed = False
        self._rolled_back = False
        self.metadata = LocalMetadataStore(self)
        self.journal = LocalJournalStore(self)

    @property
    def sqlite_connection(self) -> sqlite3.Connection:
        return self._storage.sqlite_connection

    def require_durable(self) -> None:
        self._storage.require_durable()

    def observe(self, layer: str, duration_ns: int) -> None:
        self._storage.observe(layer, duration_ns)

    @property
    def objects(self) -> LocalObjectStore:
        """Immutable object store; what is put outlives a rollback."""
        return self._storage.objects

    def execute_write[T](self, operation: Callable[[], T]) -> T:
        """Execute directly inside the already-open local transaction."""
        self.require_open()
        return operation()

    def rollback(self) -> None:
        """Explicitly roll back and prevent further transaction-bound writes."""
        self.require_open()
        if self.sqlite_connection.in_transaction:
            self.sqlite_connection.execute("ROLLBACK")
        self._rolled_back = True
        self._closed = True

    def require_open(self) -> None:
        """Reject use after rollback or context exit."""
        if self._closed or self._rolled_back:
            raise TransactionStateError("local transaction is no longer active")

    def journal_appended(self, record: JournalRecord) -> None:
        _journal_appended(self, record)


__all__ = [
    "LocalStorage",
    "LocalTransaction",
    "StorageTransaction",
]
