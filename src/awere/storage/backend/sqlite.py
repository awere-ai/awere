"""SQLite connection policy and layout for working stores (Architecture §9)."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from pathlib import Path

from awere.base.canonical import canonical_bytes
from awere.base.experiment_layout import DATABASE_FILENAME
from awere.base.sqlite_sidecars import Sidecars
from awere.base.versions import version_error
from awere.values.errors import (
    StorageRecoveryRequiredError,
    StoreLayoutError,
    StoreLayoutMissingError,
)

BUSY_TIMEOUT_MS = 5_000
_RETIRED_CONNECTIONS = 4
"""Replaced read connections kept open for statements still in flight."""

LAYOUT_VERSION = 1
"""Version 1 of the working-store layout; every other version is refused."""
LAYOUT_ID = "awere.store-layout"

LAYOUT = (
    # Run and attempt records (S7 7.3).
    """
    CREATE TABLE metadata_records (
        kind TEXT NOT NULL,
        identity TEXT NOT NULL,
        record_version INTEGER NOT NULL CHECK(record_version >= 1),
        revision INTEGER NOT NULL CHECK(revision >= 1),
        created_at_unix_ns INTEGER NOT NULL CHECK(created_at_unix_ns >= 0),
        updated_at_unix_ns INTEGER NOT NULL CHECK(updated_at_unix_ns >= created_at_unix_ns),
        payload_json BLOB NOT NULL,
        PRIMARY KEY (kind, identity)
    ) WITHOUT ROWID
    """,
    # One append-only journal stream per attempt (S7 7.5).
    """
    CREATE TABLE journal_records (
        stream_id TEXT NOT NULL,
        sequence INTEGER NOT NULL CHECK(sequence >= 1),
        record_type TEXT NOT NULL CHECK(length(record_type) > 0),
        record_version INTEGER NOT NULL CHECK(record_version >= 1),
        payload_json BLOB NOT NULL,
        payload_digest TEXT NOT NULL,
        created_at_unix_ns INTEGER NOT NULL CHECK(created_at_unix_ns >= 0),
        PRIMARY KEY (stream_id, sequence)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER journal_records_no_update
    BEFORE UPDATE ON journal_records
    BEGIN SELECT RAISE(ABORT, 'journal history is append-only'); END
    """,
    """
    CREATE TRIGGER journal_records_no_delete
    BEFORE DELETE ON journal_records
    BEGIN SELECT RAISE(ABORT, 'journal history is append-only'); END
    """,
    # The chained journal digest after each record (S7 7.5.1), written in the
    # transaction that appends the record.
    """
    CREATE TABLE journal_integrity (
        stream_id TEXT NOT NULL,
        sequence INTEGER NOT NULL CHECK(sequence >= 1),
        chain_digest TEXT NOT NULL,
        PRIMARY KEY (stream_id, sequence)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER journal_integrity_no_update
    BEFORE UPDATE ON journal_integrity
    BEGIN SELECT RAISE(ABORT, 'journal integrity is append-only'); END
    """,
    """
    CREATE TRIGGER journal_integrity_no_delete
    BEFORE DELETE ON journal_integrity
    BEGIN SELECT RAISE(ABORT, 'journal integrity is append-only'); END
    """,
    # Objects of at most `ROW_BYTES`, by the raw SHA-256 of their bytes.
    # Larger objects are page files (notes/ARCHITECTURE.md §9).
    """
    CREATE TABLE objects (
        digest BLOB PRIMARY KEY CHECK(length(digest) = 32),
        data BLOB NOT NULL CHECK(length(data) <= 1048576)
    )
    """,
    """
    CREATE TRIGGER objects_no_update
    BEFORE UPDATE ON objects
    BEGIN SELECT RAISE(ABORT, 'objects are immutable'); END
    """,
)


def layout_checksum() -> str:
    """Stable checksum over the layout identity, version and exact statements."""
    return hashlib.sha256(
        canonical_bytes(
            {"version": LAYOUT_VERSION, "layout_id": LAYOUT_ID, "statements": LAYOUT}
        )
    ).hexdigest()


class SQLiteDatabase:
    """One configured local SQLite connection with a validated store layout.

    With `threads`, the connection may be used from any thread; its user
    serializes the calls.
    """

    def __init__(
        self, storage_root: Path, *, read_only: bool = False, threads: bool = False
    ) -> None:
        self.root = storage_root
        self.path = storage_root / DATABASE_FILENAME
        if self.path.is_symlink():
            raise StoreLayoutError("SQLite database path cannot be a symlink")
        if read_only and not self.path.is_file():
            raise StoreLayoutError("read-only SQLite database does not exist")
        self._read_only = read_only
        self._immutable = False
        self._opened_stamp = (0, 0, 0)
        self._retired: list[sqlite3.Connection] = []
        try:
            target: str | Path = self.path
            if read_only:
                target = read_only_target(self.path, storage_root)
                self._immutable = "immutable=1" in target
                self._opened_stamp = self._stamp()
            self._threads = threads
            connection = sqlite3.connect(
                target,
                isolation_level=None,
                timeout=BUSY_TIMEOUT_MS / 1_000,
                uri=read_only,
                check_same_thread=not threads,
            )
            connection.row_factory = sqlite3.Row
            self._conn = connection
            if read_only:
                self._configure_read_only()
                if _validate(connection, storage_root) is None:
                    raise StoreLayoutMissingError(
                        "read-only database lacks its store layout"
                    )
            else:
                # An older store is refused before WAL setup or any write.
                created = _validate(connection, storage_root) is not None
                self._configure()
                if not created:
                    self._create_layout()
                try:
                    self.path.chmod(0o600)
                except OSError:
                    pass
        except sqlite3.DatabaseError as error:
            if "connection" in locals():
                connection.close()
            raise StoreLayoutError(
                f"working-store database cannot be read: {error}"
            ) from error
        except BaseException:
            if "connection" in locals():
                connection.close()
            raise

    @property
    def layout_version(self) -> int:
        """The validated store layout version."""
        return LAYOUT_VERSION

    @property
    def connection(self) -> sqlite3.Connection:
        """The connection; a read of a stopped store follows the store when it changes.

        A connection opened ``immutable`` (nothing but the database file existed)
        sees the file as it was and does not notice a writer. Outside a
        transaction, the next use replaces it with a fresh connection when a
        writer has created the wal-index (an ordinary read-only connection,
        which reads the committed prefix of the live store) or has changed the
        database file since. The check is between statements: one statement that is
        under way when a writer first checkpoints the database file may return a
        torn page (SQLite does not define reads of an ``immutable`` file that
        changes). The caller can repeat the command (S7 7.4.1).
        """
        if self._immutable and not self._conn.in_transaction:
            if os.path.lexists(self.path.with_name(self.path.name + "-shm")):
                self._reopen()
            elif self._stamp() != self._opened_stamp:
                self._reopen()
        return self._conn

    def _stamp(self) -> tuple[int, int, int]:
        try:
            state = self.path.stat()
        except OSError:
            return (0, 0, 0)
        return (state.st_mtime_ns, state.st_size, state.st_ino)

    def _reopen(self) -> None:
        stamp = self._stamp()
        target = read_only_target(self.path, self.root)
        connection = sqlite3.connect(
            target,
            isolation_level=None,
            timeout=BUSY_TIMEOUT_MS / 1_000,
            uri=True,
            check_same_thread=not self._threads,
        )
        connection.row_factory = sqlite3.Row
        # Statements already issued on the old connection may still be read.
        self._retired.append(self._conn)
        while len(self._retired) > _RETIRED_CONNECTIONS:
            self._retired.pop(0).close()
        self._conn = connection
        self._immutable = "immutable=1" in target
        self._opened_stamp = stamp
        self._configure_read_only()

    def close(self) -> None:
        """Close the owned connection deterministically."""
        for retired in self._retired:
            retired.close()
        self._conn.close()

    def _configure(self) -> None:
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        # Garbage collection gives freed pages back (`incremental_vacuum`). It takes
        # effect only on a new database, and only before the log mode is set.
        self._conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        mode = self._conn.execute("PRAGMA journal_mode = WAL").fetchone()
        if mode is None or str(mode[0]).lower() != "wal":
            raise StoreLayoutError("SQLite WAL mode could not be enabled")
        self._conn.execute("PRAGMA synchronous = FULL")

    def _configure_read_only(self) -> None:
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        self._conn.execute("PRAGMA query_only = ON")

    def _create_layout(self) -> None:
        """Create the store layout in an empty database; leave a current one alone."""
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            # Another process may have created it since the first look.
            if _validate(self._conn, self.root) is not None:
                self._conn.execute("COMMIT")
                return
            self._conn.execute(
                """
                CREATE TABLE store_layout (
                    version INTEGER PRIMARY KEY CHECK(version >= 1),
                    layout_id TEXT NOT NULL,
                    checksum TEXT NOT NULL,
                    applied_at_unix_ns INTEGER NOT NULL CHECK(applied_at_unix_ns >= 0)
                )
                """
            )
            for statement in LAYOUT:
                self._conn.execute(statement)
            self._conn.execute(
                "INSERT INTO store_layout "
                "(version, layout_id, checksum, applied_at_unix_ns) VALUES (?, ?, ?, ?)",
                (LAYOUT_VERSION, LAYOUT_ID, layout_checksum(), time.time_ns()),
            )
            self._conn.execute("COMMIT")
        except sqlite3.Error as error:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise StoreLayoutError(
                "SQLite store layout creation failed",
                details={"version": LAYOUT_VERSION, "layout_id": LAYOUT_ID},
            ) from error
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise


def read_only_target(path: Path, storage_root: Path) -> str:
    """The URI that reads the database without writing a byte into its directory (S7 7.4.1).

    A stopped store (no sidecar files, or only an empty log) is opened
    ``immutable``: no lock, no ``-wal`` or ``-shm`` is created and nothing is
    recovered or checkpointed. A store with a wal-index (``-shm``) is opened
    read-only, which reads a snapshot of the committed prefix of a live store; the
    only effect is on the wal-index, which is derived data: a read mark, or its
    rebuild when a live reader left the log behind after the writer closed (a
    read-only connection cannot checkpoint). A log that holds commits but has no
    wal-index, or a hot rollback journal, is what a crash leaves; opening it would
    repair it, so it is refused.

    Raises:
        StorageRecoveryRequiredError: Opening the store would recover it.
    """
    base = path.resolve().as_uri()
    sidecars = Sidecars(path)
    query, problem = sidecars.read_mode()
    if problem is None:
        return f"{base}?{query}"
    why = (
        "a crash left a write-ahead log with commits and no wal-index, or a rollback "
        "journal; reading it would repair the store, and reads never write into a "
        "store"
    )
    fix = (
        "open it once with a writing command, for example restore the run or "
        "`awere gc` it, then read it"
    )
    stopped = f"reading the working store {storage_root}"
    raise StorageRecoveryRequiredError(
        f"stopped: {stopped}; why: {why}; fix: {fix}",
        details={
            "storage_root": str(storage_root),
            "stopped": stopped,
            "why": why,
            "fix": fix,
            "wal_bytes": sidecars.wal_bytes,
            "wal_index": sidecars.wal_index,
            "rollback_journal": sidecars.rollback_journal,
        },
    )


def preflight_read_write_open(storage_root: Path) -> None:
    """Refuse an existing database that a read-write open would refuse, changing nothing.

    Runs before a caller hardens or populates an existing root. It never creates
    SQLite sidecars: a database without ``-wal``/``-shm``/``-journal`` files is
    fully checkpointed and is read as an immutable file; a database whose WAL and
    index already exist is read through an ordinary read-only connection. Any
    other sidecar state, an unreadable file, or a sidecar appearing during the
    immutable read leaves the decision to the authoritative read-write open.

    Raises:
        StoreLayoutError: The database path is a symlink, or the database was
            of an unsupported format or version, or has a changed layout.
    """
    path = storage_root / DATABASE_FILENAME
    if path.is_symlink():
        raise StoreLayoutError("SQLite database path cannot be a symlink")
    if not path.is_file():
        return
    sidecars = tuple(
        path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal")
    )
    present = tuple(os.path.lexists(sidecar) for sidecar in sidecars)
    if present == (False, False, False):
        query = "mode=ro&immutable=1"
    elif present == (True, True, False):
        query = "mode=ro"
    else:
        return
    refusal: StoreLayoutError | None = None
    try:
        connection = sqlite3.connect(
            f"{path.resolve().as_uri()}?{query}",
            isolation_level=None,
            timeout=BUSY_TIMEOUT_MS / 1_000,
            uri=True,
        )
    except sqlite3.Error:
        return
    try:
        _validate(connection, storage_root)
    except StoreLayoutError as error:
        refusal = error
    except sqlite3.Error:
        return
    finally:
        connection.close()
    if "immutable" in query and any(os.path.lexists(value) for value in sidecars):
        # A writer started during the lock-free read; its result may be stale.
        return
    if refusal is not None:
        raise refusal


def _validate(connection: sqlite3.Connection, storage_root: Path) -> int | None:
    """The store layout version of an opened database, or None for an empty one.

    Raises:
        StoreLayoutError: The database has an unsupported version, a changed layout,
            or is not an AWERE working store.
    """
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT GLOB 'sqlite_*'"
        )
    }
    if not tables:
        return None
    if "store_layout" not in tables:
        raise StoreLayoutError(
            "not an awere.store-layout document: missing working-store layout marker"
        )
    rows = connection.execute(
        "SELECT version, layout_id, checksum FROM store_layout ORDER BY version"
    ).fetchall()
    if len(rows) != 1:
        raise StoreLayoutError("store layout history was changed")
    layout_id = str(rows[0][1])
    if layout_id != LAYOUT_ID:
        raise StoreLayoutError(
            "not an awere.store-layout document: store layout was changed"
        )
    version, checksum = int(rows[0][0]), str(rows[0][2])
    if version != LAYOUT_VERSION:
        raise version_error("awere.store-layout", version, StoreLayoutError)
    if checksum != layout_checksum():
        # The current layout under another checksum: a development build wrote
        # it before the layout was final.
        raise StoreLayoutError(
            "a development build of AWERE wrote this working store, and its layout "
            "differs from this release's"
        )
    return version
