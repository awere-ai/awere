"""Immutable SHA-256 object store: database rows for small objects, pages for others.

An object is identified by the SHA-256 of its whole bytes (S1); its reference
never names pages. An object of at most `ROW_BYTES` (1 MiB) is a row of the
`objects` table of the store's database: `put` holds it pending, and the store's
next transaction writes it before its `COMMIT` (`stage`, `forget`); past
`_SPILL_BYTES` pending, a `put` outside that transaction commits them itself.
A larger object is fsynced before `put` returns, split into fixed pages of
`PAGE_BYTES` (8 MiB): every page except the last holds exactly `PAGE_BYTES`, so
the page list is a function of the bytes (S7 7.11.1). The layout beneath the
store root:

- `objects/sha256-<hex>`: content-addressed blobs of at most one page. An object
  of at most one page is this one file, named by its own digest; the pages of a
  larger object are blobs here too, shared by every object that holds them.
- `objects/nodes/<hex>`: index nodes, each the raw 32-byte digests of at most
  `NODE_PAGES` (1,024) consecutive pages, named by the SHA-256 of the node.
- `objects/index/<hex>`: the index of an object larger than one page, named by
  the object's digest: the raw digests of its nodes in order, at most
  `MAX_NODES` (64). Page sizes follow from the object size, so an object holds
  at most 64 x 1,024 x 8 MiB = 512 GiB.
- `temporary/`: files being written.

Publication writes pages, then nodes, then the index, so an index names only
pages that are on disk. Enumeration and collection (`stored_objects`,
`collect_garbage`) are the store's own: no other module reads these rows or files.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import struct
import tempfile
import threading
import weakref
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from awere.base.digest import PREFIX, is_digest, sha256_text
from awere.storage.backend.sqlite import SQLiteDatabase
from awere.values.common import CitedObjectReference
from awere.values.errors import (
    ObjectIntegrityError,
    ObjectNotFoundError,
    StorageConflictError,
)
from awere.values.storage import (
    BytesObjectReader,
    ObjectReader,
    ObjectStore,
    VerificationMemo,
    VerifiedObject,
)

OBJECT_SCHEME = "awere-object"
_CLOSURE_MEMO_LIMIT = 100_000
_CLOSURE_STAMP = struct.Struct("<QQqqq")
_CLOSURE_MEMO_ROOTS = 4
_HEX = re.compile(r"[0-9a-f]{64}")
_READ_CHUNK = 1024 * 1024

ROW_BYTES = 1024 * 1024
"""The largest object kept as a row of the store's database. Larger ones cost a file
and a directory fsync each, which many agent states at one checkpoint would add up."""
_SPILL_BYTES = 16 * 1024 * 1024
"""Pending row bytes past which a `put` commits them itself."""
_INSERT = "INSERT OR IGNORE INTO objects (digest, data) VALUES (?, ?)"

PAGE_BYTES = 8 * 1024 * 1024
"""The page size: every page of an object except the last holds exactly this."""
NODE_PAGES = 1024
"""Pages named by one index node."""
MAX_NODES = 64
"""Index nodes of one object (one index level)."""

MAX_OBJECT_BYTES = MAX_NODES * NODE_PAGES * PAGE_BYTES
"""The largest object the store holds: 64 nodes of 1,024 pages of 8 MiB (512 GiB)."""


def max_object_bytes() -> int:
    """The largest object the store holds: 64 nodes of 1,024 pages (512 GiB)."""
    return MAX_NODES * NODE_PAGES * PAGE_BYTES


def page_count(size: int) -> int:
    """Pages of an object of `size` bytes; an empty object is one empty page."""
    return max(1, -(-size // PAGE_BYTES))


_closure_memos: OrderedDict[Path, dict[str, VerifiedObject]] = OrderedDict()
_closure_memos_lock = threading.Lock()


def _shared_closure_memo(root: Path) -> dict[str, VerifiedObject]:
    """The closure memo of one store root, shared by this process's store objects.

    What a process verified through one object-store instance is what it
    verified: another instance on the same root (a checkpoint reader opened
    after a capture, for example) trusts the same records, and still only while
    each object's file stamp equals the one taken before it was verified.
    Roots are kept in least-recently-used order.
    """
    with _closure_memos_lock:
        memo = _closure_memos.pop(root, None)
        if memo is None:
            memo = {}
        _closure_memos[root] = memo
        while len(_closure_memos) > _CLOSURE_MEMO_ROOTS:
            _closure_memos.popitem(last=False)
        return memo


@dataclass(eq=False)
class _Pending:
    """The rows of one store root that are put and not yet committed.

    Shared by every store instance on the root in this process, so that any
    transaction on the root writes every row put before it, whichever instance
    put it. `writing` is held by each transaction on the root and by each spill,
    so that a spill waits for a transaction here rather than in SQLite's busy
    timeout; `writer` is the thread of the transaction in progress.
    """

    rows: dict[bytes, bytes] = field(default_factory=dict)
    size: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    writing: threading.RLock = field(default_factory=threading.RLock)
    writer: int | None = None


_pending: weakref.WeakValueDictionary[Path, _Pending] = weakref.WeakValueDictionary()
_pending_lock = threading.Lock()


def _shared_pending(root: Path) -> _Pending:
    with _pending_lock:
        pending = _pending.get(root)
        if pending is None:
            pending = _pending[root] = _Pending()
        return pending


class LocalObjectStore(ObjectStore, VerificationMemo):
    """Content-addressed byte objects beneath one explicit local root.

    The store's `LocalStorage` (`owned`) writes pending rows in its
    transactions; a store of its own commits each row when it is put.
    """

    MAX_OBJECT_BYTES = MAX_OBJECT_BYTES
    """The largest object the store holds (512 GiB)."""

    def __init__(
        self, storage_root: Path, *, read_only: bool = False, owned: bool = False
    ) -> None:
        if not isinstance(storage_root, Path):
            raise TypeError("object-store root must be pathlib.Path")
        if storage_root.is_symlink():
            raise ObjectIntegrityError("object-store root cannot be a symlink")
        try:
            resolved_root = storage_root.resolve(strict=True)
        except FileNotFoundError as error:
            raise ObjectIntegrityError("object-store root is absent") from error
        if not resolved_root.is_dir():
            raise ObjectIntegrityError("object-store root must be a directory")
        self._root = resolved_root
        self._objects = resolved_root / "objects"
        self._objects_text = os.fspath(self._objects) + os.sep + "sha256-"
        self._nodes = resolved_root / "objects" / "nodes"
        self._index = resolved_root / "objects" / "index"
        self._temporary = resolved_root / "temporary"
        self._read_only = read_only
        self._owned = owned
        self._verified_scope: dict[str, tuple] | None = None
        # Objects verified by this process in a completed closure walk, with
        # their dependencies and the file stamp taken before verification;
        # checkpoint publication and readback reuse them while the stamp matches.
        self._closure_memo = _shared_closure_memo(resolved_root)
        self._pending = _shared_pending(resolved_root)
        # The connection for rows, usable from any thread, opened at first use.
        self._database: SQLiteDatabase | None = None
        self._database_lock = threading.Lock()
        directories = (
            resolved_root / "objects",
            self._objects,
            self._nodes,
            self._index,
            self._temporary,
        )
        for directory in directories:
            if directory.is_symlink():
                raise ObjectIntegrityError("storage directory cannot be a symlink")
            if read_only:
                if not directory.is_dir():
                    raise ObjectIntegrityError(
                        "read-only object-store directory is absent"
                    )
            else:
                directory.mkdir(exist_ok=True, mode=0o700)
            if not directory.resolve(strict=True).is_relative_to(resolved_root):
                raise ObjectIntegrityError("storage directory escapes its root")
        if not read_only:
            for directory in directories:
                try:
                    directory.chmod(0o700)
                except OSError:
                    pass

    @property
    def read_only(self) -> bool:
        """Whether publication is structurally disabled."""
        return self._read_only

    @contextmanager
    def verification_scope(self):
        """Reuse verified immutable identities only within this bounded operation.

        No decoded payload cache. Every access validates reference and file
        identity/size; mutation invalidates verification. At most 100,000 stamps
        are retained, then extra objects are verified normally. Publication and
        final run export streaming retain their independent content checks. A row
        is verified on every read.
        """
        previous = self._verified_scope
        if previous is None:
            self._verified_scope = {}
        try:
            yield self
        finally:
            self._verified_scope = previous

    @staticmethod
    def _stamp(path: Path) -> tuple:
        value = path.stat()
        return (
            value.st_dev,
            value.st_ino,
            value.st_size,
            value.st_mtime_ns,
            value.st_ctime_ns,
        )

    def _remember(self, digest: str, stamp: tuple) -> None:
        if self._verified_scope is not None and len(self._verified_scope) < 100_000:
            self._verified_scope[digest] = stamp

    def closure_stamp(self, cited_object: CitedObjectReference) -> bytes | None:
        """Packed file identity of one object without following links, or None.

        Device, inode, size, and modification and change times in nanoseconds.
        It is taken before an object is verified, so any later change to the file
        (in-place write, replacement by rename, an added hard link) changes the
        stamp.
        None means the path is absent or not a regular file and never matches;
        a row has none either, so it is verified on every walk (cheaply).
        """
        hex_digest, size = self._validated_identity(cited_object)
        if size <= ROW_BYTES:
            return None
        if size > PAGE_BYTES:
            try:
                layout = self._layout(hex_digest, size)
                files = [os.fspath(self._index / ("sha256-" + hex_digest))]
                files.extend(
                    os.fspath(self._nodes / ("sha256-" + name))
                    for name in self._node_names(hex_digest)
                )
                files.extend(self._objects_text + page for page, _ in layout)
            except (ObjectNotFoundError, ObjectIntegrityError):
                return None
        else:
            files = [self._objects_text + hex_digest]
        packed = []
        for path in files:
            try:
                value = os.lstat(path)
            except OSError:
                return None
            if not stat.S_ISREG(value.st_mode):
                return None
            packed.append(
                _CLOSURE_STAMP.pack(
                    value.st_dev,
                    value.st_ino,
                    value.st_size,
                    value.st_mtime_ns,
                    value.st_ctime_ns,
                )
            )
        if len(packed) == 1:
            return packed[0]
        return hashlib.sha256(b"".join(packed)).digest()

    def trusted(self, cited_object: CitedObjectReference) -> VerifiedObject | None:
        """The recorded verification of this exact reference if its file is unchanged.

        A recorded object is trusted only while its current stamp equals the
        stamp taken before it was verified; otherwise the caller verifies again.
        """
        recorded = self._closure_memo.get(cited_object.digest)
        if (
            recorded is None
            or recorded.reference != cited_object
            or recorded.stamp is None
        ):
            return None
        if self.closure_stamp(cited_object) != recorded.stamp:
            return None
        return recorded

    def remember(self, verified: Mapping[str, VerifiedObject]) -> None:
        """Record one completed closure walk, keeping the most recent closures.

        Every recorded object was verified by this process before it is recorded,
        together with the file stamp taken before that verification. The record is
        bounded; when full it is restarted from the latest closure.
        """
        if len(self._closure_memo) + len(verified) > _CLOSURE_MEMO_LIMIT:
            self._closure_memo.clear()
        for digest, value in verified.items():
            if len(self._closure_memo) >= _CLOSURE_MEMO_LIMIT:
                return
            self._closure_memo[digest] = value

    def close(self) -> None:
        """Commit what a store of its own holds pending, and close its connection."""
        if not self._owned and not self._read_only:
            self._spill()
        with self._database_lock:
            if self._database is not None:
                self._database.close()
                self._database = None

    def _connection(self) -> sqlite3.Connection:
        """The rows' connection; the caller holds `_database_lock`."""
        if self._database is None:
            self._database = SQLiteDatabase(
                self._root, read_only=self._read_only, threads=True
            )
            if self._owned and not self._read_only:
                # Its commits hold rows only, which no record cites yet; the
                # store's flush covers them (S7 7.7).
                self._database.connection.execute("PRAGMA synchronous = NORMAL")
        return self._database.connection

    def _row(self, raw: bytes) -> bytes | None:
        """The bytes of a pending or committed row (not verified), or None."""
        with self._pending.lock:
            data = self._pending.rows.get(raw)
        if data is not None:
            return data
        with self._database_lock:
            found = (
                self._connection()
                .execute("SELECT data FROM objects WHERE digest = ?", (raw,))
                .fetchone()
            )
        return None if found is None else bytes(found[0])

    def _row_size(self, raw: bytes) -> int | None:
        with self._pending.lock:
            data = self._pending.rows.get(raw)
        if data is not None:
            return len(data)
        with self._database_lock:
            found = (
                self._connection()
                .execute("SELECT length(data) FROM objects WHERE digest = ?", (raw,))
                .fetchone()
            )
        return None if found is None else int(found[0])

    def _add(self, raw: bytes, data: bytes) -> None:
        """Keep a row pending; commit the pending rows when it is time."""
        pending = self._pending
        with pending.lock:
            if raw not in pending.rows:
                pending.rows[raw] = data
                pending.size += len(data)
            spill = not self._owned or (
                pending.size > _SPILL_BYTES and pending.writer != threading.get_ident()
            )
        if spill:
            self._spill()

    def _spill(self) -> None:
        """Commit the pending rows in a transaction of their own.

        It waits for a transaction on the root in progress (`writing`), and never
        runs inside one on this thread: that one writes them at its commit.
        """
        pending = self._pending
        with pending.writing:
            with pending.lock:
                batch = dict(pending.rows)
            if not batch:
                return
            with self._database_lock:
                connection = self._connection()
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.executemany(_INSERT, batch.items())
                    connection.execute("COMMIT")
                except BaseException:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    raise
            self.forget(batch)

    @contextmanager
    def writing(self) -> Iterator[None]:
        """Held by the store's transaction from `BEGIN` to its end."""
        pending = self._pending
        with pending.writing:
            outer, pending.writer = pending.writer, threading.get_ident()
            try:
                yield
            finally:
                pending.writer = outer

    def stage(self, connection: sqlite3.Connection) -> dict[bytes, bytes]:
        """Write every pending row in the open transaction of `connection`; the rows
        stay pending until `forget` is told that the transaction committed."""
        with self._pending.lock:
            batch = dict(self._pending.rows)
        if batch:
            connection.executemany(_INSERT, batch.items())
        return batch

    def forget(self, batch: Mapping[bytes, bytes]) -> None:
        """The rows of `batch` are committed: they are pending no more."""
        pending = self._pending
        with pending.lock:
            for raw, data in batch.items():
                if pending.rows.get(raw) is data:
                    del pending.rows[raw]
                    pending.size -= len(data)

    @property
    def pending_rows(self) -> int:
        """Rows put on this root and not yet committed."""
        with self._pending.lock:
            return len(self._pending.rows)

    def _confirm_reuse(self, path: Path) -> None:
        """Hash verification alone can succeed from the previous writer's cache.

        Its fsync may have failed, or it died between the link and the directory
        fsync. Confirm both the file and its name before the object is reused.
        """
        self._fsync_file(path)
        self._fsync_directory(path.parent)

    def put(
        self, data: bytes, *, media_type: str | None = None
    ) -> CitedObjectReference:
        """Publish exact bytes under their digest.

        A row is pending until the store's next transaction commits it, so no
        record can cite it before it is in the log; a file is fsynced, and the
        directory after its link, before `put` returns. An existing file of the
        same digest that fails verification (one a machine crash left named but
        incomplete) is replaced. An object larger than one page is written page
        by page (`writer`).
        """
        if self._read_only:
            raise ObjectIntegrityError("read-only object store rejects publication")
        if not isinstance(data, bytes):
            raise TypeError("object data must be exact bytes")
        _check_media_type(media_type)
        raw = hashlib.sha256(data).digest()
        cited_object = _reference(raw.hex(), len(data), media_type)
        if len(data) <= ROW_BYTES:
            self._add(raw, data)
            return cited_object
        final = self._objects / ("sha256-" + raw.hex())
        if len(data) <= PAGE_BYTES and final.is_file() and not final.is_symlink():
            try:
                self._verify_file(raw.hex(), len(data))
            except ObjectIntegrityError:
                pass  # replaced by the writer
            else:
                self._confirm_reuse(final)
                return cited_object
        with self.writer(media_type=media_type) as writer:
            writer.write(data)
            return writer.commit()

    def _place(self, temporary: Path, cited_object: CitedObjectReference) -> None:
        """Publish a written and fsynced temporary file as an object of one page."""
        hex_digest, size = self._validated_identity(cited_object)
        final = self._objects / ("sha256-" + hex_digest)
        if final.exists() or final.is_symlink():
            try:
                self._verify_file(hex_digest, size)
            except ObjectIntegrityError:
                if final.is_symlink() or not final.is_file():
                    temporary.unlink(missing_ok=True)
                    raise
                self._link(temporary, final, hex_digest, size, replace=True)
            else:
                temporary.unlink(missing_ok=True)
                self._confirm_reuse(final)
                return
        else:
            self._link(temporary, final, hex_digest, size, replace=False)
        self._verify_file(hex_digest, size)

    def writer(
        self, *, media_type: str | None = None, background: bool = False
    ) -> ObjectWriter:
        """An incremental writer: `write` chunks, then `commit` (or `abort`).

        Bytes are spooled one page at a time, never held whole; full pages
        are published as they complete, and the object becomes visible at
        `commit`. With `background`, the fsync and publication of each full page
        run in a worker thread, so that `write` never waits for the disk (an
        event loop that receives chunks keeps serving); `commit` and `abort`
        wait for them.
        """
        if self._read_only:
            raise ObjectIntegrityError("read-only object store rejects publication")
        _check_media_type(media_type)
        return ObjectWriter(self, media_type, background=background)

    def copy_from(
        self, source: ObjectStore, cited_object: CitedObjectReference
    ) -> CitedObjectReference:
        """Publish an object of another store, streaming and verifying it."""
        size = cited_object.size
        if size is not None and size <= ROW_BYTES:
            data = source.get(cited_object)
            self._add(hashlib.sha256(data).digest(), data)
            return cited_object
        with (
            source.open(cited_object) as reader,
            self.writer(media_type=cited_object.media_type) as writer,
        ):
            for chunk in reader.chunks():
                writer.write(chunk)
            return writer.commit(digest=cited_object.digest, size=cited_object.size)

    def _link(
        self,
        temporary: Path,
        final: Path,
        hex_digest: str,
        size: int,
        *,
        replace: bool,
        sync_directory: bool = True,
    ) -> None:
        """Publish a written and fsynced temporary file as a blob."""
        try:
            if replace:
                os.replace(temporary, final)
            else:
                os.link(temporary, final)
            if sync_directory:
                self._fsync_directory(self._objects)
        except FileExistsError:
            self._verify_file(hex_digest, size)
            self._confirm_reuse(final)
        finally:
            temporary.unlink(missing_ok=True)

    def _publish_page(self, temporary: Path, hex_digest: str, size: int) -> None:
        """Publish a fsynced page file of a multi-page object (directory synced later).

        An existing blob of that digest is kept when it verifies, and replaced
        when it does not (a file a machine crash left named but incomplete).
        """
        final = self._objects / ("sha256-" + hex_digest)
        if final.exists() or final.is_symlink():
            if final.is_symlink() or not final.is_file():
                temporary.unlink(missing_ok=True)
                raise ObjectIntegrityError(
                    "content-addressed object cannot be a symlink"
                )
            try:
                self._verify_file(hex_digest, size)
            except ObjectIntegrityError:
                self._link(temporary, final, hex_digest, size, replace=True)
            else:
                temporary.unlink(missing_ok=True)
                self._confirm_reuse(final)
            return
        self._link(
            temporary, final, hex_digest, size, replace=False, sync_directory=False
        )

    def _put_structure(self, directory: Path, name: str, data: bytes) -> None:
        """Durably publish a small node or index file, replacing a differing one."""
        final = directory / ("sha256-" + name)
        try:
            existing = _read_regular(final)
        except ObjectNotFoundError:
            existing = None
        except ObjectIntegrityError:
            if final.is_symlink() or final.is_dir():
                raise
            existing = b""
        if existing == data:
            self._confirm_reuse(final)
            return
        descriptor, temporary_name = tempfile.mkstemp(
            prefix="structure-", dir=self._temporary
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if existing is None:
                try:
                    os.link(temporary, final)
                except FileExistsError:
                    if _read_regular(final) != data:
                        os.replace(temporary, final)
            else:
                os.replace(temporary, final)
            self._fsync_directory(directory)
        finally:
            temporary.unlink(missing_ok=True)

    def _publish_large(self, hex_digest: str, pages: list[bytes]) -> None:
        """Publish the nodes and the index of a multi-page object whose pages are linked."""
        self._fsync_directory(self._objects)
        nodes: list[bytes] = []
        for start in range(0, len(pages), NODE_PAGES):
            node = b"".join(pages[start : start + NODE_PAGES])
            raw = hashlib.sha256(node).digest()
            self._put_structure(self._nodes, raw.hex(), node)
            nodes.append(raw)
        self._put_structure(self._index, hex_digest, b"".join(nodes))

    def _index_pages(self, hex_digest: str) -> list[str]:
        """The page digests of a multi-page object, from its index and nodes.

        Raises:
            ObjectNotFoundError: no index, or a node is missing.
            ObjectIntegrityError: the index or a node is malformed or corrupt.
        """
        raw = _read_regular(self._index / ("sha256-" + hex_digest))
        if not raw or len(raw) % 32 or len(raw) > 32 * MAX_NODES:
            raise ObjectIntegrityError(
                "object index is malformed", details={"digest": f"sha256:{hex_digest}"}
            )
        pages: list[str] = []
        count = len(raw) // 32
        for position in range(count):
            name = raw[32 * position : 32 * position + 32].hex()
            node = _read_regular(self._nodes / ("sha256-" + name))
            if (
                not node
                or len(node) % 32
                or len(node) > 32 * NODE_PAGES
                or (position < count - 1 and len(node) != 32 * NODE_PAGES)
                or hashlib.sha256(node).hexdigest() != name
            ):
                raise ObjectIntegrityError(
                    "object index node is corrupt",
                    details={"digest": f"sha256:{hex_digest}", "node": name},
                )
            pages.extend(node[i : i + 32].hex() for i in range(0, len(node), 32))
        return pages

    def _layout(self, hex_digest: str, size: int) -> list[tuple[str, int]]:
        """The `(page digest, page size)` list of an object of `size` bytes."""
        if size <= PAGE_BYTES:
            return [(hex_digest, size)]
        if size > max_object_bytes():
            raise ObjectIntegrityError(
                "object exceeds the largest object size of the store (512 GiB)",
                details={"size": size},
            )
        pages = self._index_pages(hex_digest)
        if len(pages) != page_count(size):
            raise ObjectIntegrityError(
                "object index differs from the object size",
                details={"digest": f"sha256:{hex_digest}", "size": size},
            )
        last = size - (len(pages) - 1) * PAGE_BYTES
        return [(page, PAGE_BYTES) for page in pages[:-1]] + [(pages[-1], last)]

    def _large_stamp(self, hex_digest: str, layout: list[tuple[str, int]]) -> tuple:
        """File identities of every file of a multi-page object, in order."""
        files = [self._index / ("sha256-" + hex_digest)]
        files.extend(
            self._nodes / ("sha256-" + name) for name in self._node_names(hex_digest)
        )
        files.extend(self._objects / ("sha256-" + page) for page, _ in layout)
        stamps = []
        for path in files:
            try:
                stamps.append(self._stamp(path))
            except FileNotFoundError:
                raise ObjectNotFoundError(
                    "content-addressed object is missing",
                    details={"digest": f"sha256:{hex_digest}"},
                ) from None
        return tuple(stamps)

    def _node_names(self, hex_digest: str) -> list[str]:
        raw = _read_regular(self._index / ("sha256-" + hex_digest))
        return [raw[i : i + 32].hex() for i in range(0, len(raw), 32)]

    def _held_row(self, cited_object: CitedObjectReference) -> bytes:
        """The bytes of a row object, verified on every read (cheaper than a stamp)."""
        digest, size = cited_object.locator, cited_object.size
        data = self._row(bytes.fromhex(digest.removeprefix(PREFIX)))
        if data is None:
            raise ObjectNotFoundError(
                "content-addressed object is missing", details={"digest": digest}
            )
        self._verify_bytes(data, digest, size or 0)
        return data

    def get(self, cited_object: CitedObjectReference) -> bytes:
        """Read an object only after checking canonical reference and integrity."""
        hex_digest, expected_size = self._validated_identity(cited_object)
        expected_digest = cited_object.locator
        if expected_size <= ROW_BYTES:
            return self._held_row(cited_object)
        if expected_size > PAGE_BYTES:
            return self._get_large(hex_digest, expected_digest, expected_size)
        path = self._objects / ("sha256-" + hex_digest)
        if path.is_symlink():
            raise ObjectIntegrityError("content-addressed object cannot be a symlink")
        if not path.is_file():
            raise ObjectNotFoundError(
                "content-addressed object is missing",
                details={"digest": expected_digest},
            )
        before = self._stamp(path)
        if before[2] != expected_size:
            raise ObjectIntegrityError("content-addressed object size differs")
        data = path.read_bytes()
        after = self._stamp(path)
        # Hard-link replication or chmod can change ctime without changing bytes.
        # Keep ctime in reuse stamps, but do not refuse such a metadata change when
        # the complete read still passes size and digest validation.
        if before[:4] != after[:4]:
            raise ObjectIntegrityError("content-addressed object changed during read")
        if (
            before != after
            or self._verified_scope is None
            or self._verified_scope.get(expected_digest) != after
        ):
            self._verify_bytes(data, expected_digest, expected_size)
            if before == after:
                self._remember(expected_digest, after)
        return data

    def _get_large(self, hex_digest: str, digest: str, size: int) -> bytes:
        layout = self._layout(hex_digest, size)
        before = self._large_stamp(hex_digest, layout)
        parts = []
        for page, page_size in layout:
            data = _read_regular(self._objects / ("sha256-" + page))
            if len(data) != page_size:
                raise ObjectIntegrityError(
                    "object page size differs", details={"digest": digest}
                )
            parts.append(data)
        data = b"".join(parts)
        after = self._large_stamp(hex_digest, layout)
        if not _unchanged(before, after):
            raise ObjectIntegrityError("content-addressed object changed during read")
        if (
            before != after
            or self._verified_scope is None
            or self._verified_scope.get(digest) != after
        ):
            self._verify_bytes(data, digest, size)
            if before == after:
                self._remember(digest, after)
        return data

    def open(self, cited_object: CitedObjectReference) -> ObjectReader:
        """A streaming reader of the object; a file is never read whole.

        Raises:
            ObjectNotFoundError: the object (its index, for a multi-page
                object) is not held.
        """
        hex_digest, size = self._validated_identity(cited_object)
        if size <= ROW_BYTES:
            return BytesObjectReader(self._held_row(cited_object))
        layout = self._layout(hex_digest, size)
        if size <= PAGE_BYTES:
            path = self._objects / ("sha256-" + hex_digest)
            if path.is_symlink():
                raise ObjectIntegrityError(
                    "content-addressed object cannot be a symlink"
                )
            if not path.is_file():
                raise ObjectNotFoundError(
                    "content-addressed object is missing",
                    details={"digest": cited_object.locator},
                )
        return _StoreReader(self._objects, cited_object.locator, size, layout)

    def has(self, cited_object: CitedObjectReference) -> bool:
        """Whether the object is held and verifies."""
        try:
            self.verify(cited_object)
        except (ObjectNotFoundError, ObjectIntegrityError):
            return False
        return True

    def holds(self, cited_object: CitedObjectReference) -> bool:
        """Whether the row of the object, or its files, are there with the sizes its
        digest's layout needs, and nothing is hashed. A caller that publishes a
        reference to it is checked by the closure verification of its transaction;
        `has` is the check that reads every byte."""
        try:
            hex_digest, size = self._validated_identity(cited_object)
            if size <= ROW_BYTES:
                return self._row_size(bytes.fromhex(hex_digest)) == size
            return all(
                _blob_size(self._objects / ("sha256-" + page)) == page_size
                for page, page_size in self._layout(hex_digest, size)
            )
        except (ObjectNotFoundError, ObjectIntegrityError):
            return False

    def size(self, digest: str) -> int | None:
        """The size of the held object with this digest, or None (not verified)."""
        hex_digest = digest.removeprefix("sha256:")
        if not _HEX.fullmatch(hex_digest):
            return None
        row = self._row_size(bytes.fromhex(hex_digest))
        if row is not None:
            return row
        try:
            pages = self._index_pages(hex_digest)
        except ObjectNotFoundError:
            pass
        except ObjectIntegrityError:
            return None
        else:
            last = _blob_size(self._objects / ("sha256-" + pages[-1]))
            return None if last is None else (len(pages) - 1) * PAGE_BYTES + last
        return _blob_size(self._objects / ("sha256-" + hex_digest))

    def _committed_rows(self) -> list[tuple[bytes, int]]:
        with self._database_lock:
            return [
                (bytes(raw), int(size))
                for raw, size in self._connection().execute(
                    "SELECT digest, length(data) FROM objects"
                )
            ]

    def stored_objects(self) -> Iterator[tuple[str, int]]:
        """`(hex digest, size)` of every object held: committed rows, then files.

        A multi-page object is listed once; a page is listed as an object of
        its own only when no multi-page object holds it.
        """
        yield from ((raw.hex(), size) for raw, size in self._committed_rows())
        held_pages: set[str] = set()
        large: list[tuple[str, int]] = []
        for name in _names(self._index):
            try:
                pages = self._index_pages(name)
            except (ObjectNotFoundError, ObjectIntegrityError):
                continue
            last = _blob_size(self._objects / ("sha256-" + pages[-1]))
            if last is None:
                continue
            held_pages.update(pages)
            large.append((name, (len(pages) - 1) * PAGE_BYTES + last))
        yield from large
        for name in _names(self._objects):
            if name not in held_pages:
                size = _blob_size(self._objects / ("sha256-" + name))
                if size is not None:
                    yield name, size

    def collect_garbage(self, keep: Iterable[str], *, delete: bool) -> Garbage:
        """Find, and with `delete` remove, every row and file no kept object uses.

        `keep` holds the hex digests of the objects to keep (objects that are
        not held are ignored). A page that a kept multi-page object uses is
        kept even when it is not itself kept. With `delete`, the rows go in one
        transaction and the database's freed pages are given back
        (`incremental_vacuum`; the file shrinks when its log is next
        checkpointed, at the latest when the store is closed), and the files
        left in `temporary/` by writes that never finished (a process killed
        mid-page) are removed too: collection runs only while the store is
        claimed, so no write is in progress. Rows still pending are not
        collected.

        Raises:
            StorageConflictError: the index or a node of a kept object is
                missing or corrupt; nothing is deleted.
        """
        kept = set(keep)
        garbage_rows = [
            (raw, size) for raw, size in self._committed_rows() if raw.hex() not in kept
        ]
        objects = len(garbage_rows)
        freed = sum(size for _, size in garbage_rows)
        used_pages = set(kept)
        used_nodes: set[str] = set()
        garbage_index: list[str] = []
        pages_of_garbage: set[str] = set()
        for name in _names(self._index):
            try:
                nodes = self._node_names(name)
                pages = self._index_pages(name)
            except (ObjectNotFoundError, ObjectIntegrityError) as error:
                if name in kept:
                    raise StorageConflictError(
                        "the index of a kept object is missing or corrupt; "
                        "garbage collection is refused",
                        details={"digest": f"sha256:{name}"},
                    ) from error
                garbage_index.append(name)
                continue
            if name in kept:
                used_nodes.update(nodes)
                used_pages.update(pages)
            else:
                garbage_index.append(name)
                pages_of_garbage.update(pages)
        objects += len(garbage_index)
        freed += sum(
            _blob_size(self._index / ("sha256-" + name)) or 0 for name in garbage_index
        )
        garbage_nodes = [n for n in _names(self._nodes) if n not in used_nodes]
        freed += sum(
            _blob_size(self._nodes / ("sha256-" + name)) or 0 for name in garbage_nodes
        )
        garbage_pages = []
        for name in _names(self._objects):
            if name in used_pages:
                continue
            garbage_pages.append(name)
            freed += _blob_size(self._objects / ("sha256-" + name)) or 0
            if name not in pages_of_garbage:
                objects += 1
        if delete:
            if garbage_rows:
                self._delete_rows([raw for raw, _ in garbage_rows])
            # The index goes first, so that no index ever names a missing page.
            for directory, names in (
                (self._index, garbage_index),
                (self._nodes, garbage_nodes),
                (self._objects, garbage_pages),
            ):
                for name in names:
                    (directory / ("sha256-" + name)).unlink(missing_ok=True)
                if names:
                    self._fsync_directory(directory)
            self._closure_memo.clear()
            if self._verified_scope is not None:
                self._verified_scope.clear()
        leftovers = _leftover_temporaries(self._temporary)
        freed += sum(size for _, size in leftovers)
        if delete:
            for path, _ in leftovers:
                path.unlink(missing_ok=True)
        return Garbage(objects, freed)

    def _delete_rows(self, digests: list[bytes]) -> None:
        """Delete rows in one transaction, then give the freed pages back."""
        with self._pending.writing, self._database_lock:
            connection = self._connection()
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.executemany(
                    "DELETE FROM objects WHERE digest = ?", ((raw,) for raw in digests)
                )
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            # One step frees one page; all of them run here.
            connection.execute("PRAGMA incremental_vacuum").fetchall()

    def verify(self, cited_object: CitedObjectReference) -> None:
        """Verify canonical identity, exact size, and SHA-256 content.

        For a multi-page object, every page is checked against its digest as
        well as the whole bytes against the object digest.
        """
        hex_digest, expected_size = self._validated_identity(cited_object)
        if expected_size <= ROW_BYTES:
            self._held_row(cited_object)
        elif expected_size > PAGE_BYTES:
            self._verify_large(hex_digest, cited_object.locator, expected_size)
        else:
            self._verify_file(hex_digest, expected_size)

    def _verify_file(self, hex_digest: str, expected_size: int) -> None:
        """Stream and verify one blob file (an object of one page, or a page)."""
        expected_digest = f"sha256:{hex_digest}"
        path = self._objects / ("sha256-" + hex_digest)
        if path.is_symlink():
            raise ObjectIntegrityError("content-addressed object cannot be a symlink")
        if not path.is_file():
            raise ObjectNotFoundError(
                "content-addressed object is missing",
                details={"digest": expected_digest},
            )
        before = self._stamp(path)
        if before[2] != expected_size:
            raise ObjectIntegrityError("content-addressed object size differs")
        if (
            self._verified_scope is not None
            and self._verified_scope.get(expected_digest) == before
        ):
            return
        hasher = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(_READ_CHUNK), b""):
                hasher.update(chunk)
                size += len(chunk)
        after = self._stamp(path)
        if before[:4] != after[:4]:
            raise ObjectIntegrityError(
                "content-addressed object changed during verification"
            )
        actual_digest = f"sha256:{hasher.hexdigest()}"
        if size != expected_size or actual_digest != expected_digest:
            raise ObjectIntegrityError(
                "content-addressed object failed integrity verification",
                details={
                    "expected_digest": expected_digest,
                    "actual_digest": actual_digest,
                    "expected_size": expected_size,
                    "actual_size": size,
                },
            )

        # A ctime-only race was content-verified, but is not a stable memo stamp.
        if before == after:
            self._remember(expected_digest, after)

    def _verify_large(self, hex_digest: str, digest: str, size: int) -> None:
        layout = self._layout(hex_digest, size)
        before = self._large_stamp(hex_digest, layout)
        if (
            self._verified_scope is not None
            and self._verified_scope.get(digest) == before
        ):
            return
        whole = hashlib.sha256()
        total = 0
        for page, page_size in layout:
            path = self._objects / ("sha256-" + page)
            if path.is_symlink() or not path.is_file():
                raise ObjectNotFoundError(
                    "an object page is missing",
                    details={"digest": digest, "page": f"sha256:{page}"},
                )
            hasher = hashlib.sha256()
            read = 0
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(_READ_CHUNK), b""):
                    hasher.update(chunk)
                    whole.update(chunk)
                    read += len(chunk)
            if read != page_size or hasher.hexdigest() != page:
                raise ObjectIntegrityError(
                    "an object page failed integrity verification",
                    details={"digest": digest, "page": f"sha256:{page}"},
                )
            total += read
        after = self._large_stamp(hex_digest, layout)
        if not _unchanged(before, after):
            raise ObjectIntegrityError(
                "content-addressed object changed during verification"
            )
        actual = f"sha256:{whole.hexdigest()}"
        if total != size or actual != digest:
            raise ObjectIntegrityError(
                "content-addressed object failed integrity verification",
                details={
                    "expected_digest": digest,
                    "actual_digest": actual,
                    "expected_size": size,
                    "actual_size": total,
                },
            )
        if before == after:
            self._remember(digest, after)

    @staticmethod
    def _validated_identity(cited_object: CitedObjectReference) -> tuple[str, int]:
        """Hex digest and size of one canonical object reference, or refuse it."""
        if not isinstance(cited_object, CitedObjectReference):
            raise ObjectIntegrityError("object reference has the wrong type")
        if cited_object.scheme != OBJECT_SCHEME:
            raise ObjectIntegrityError("object reference scheme is not canonical")
        if (
            not is_digest(cited_object.locator)
            or cited_object.digest != cited_object.locator
            or cited_object.size is None
        ):
            raise ObjectIntegrityError("object reference identity is not canonical")
        return cited_object.locator.removeprefix(PREFIX), cited_object.size

    @staticmethod
    def _verify_bytes(data: bytes, expected_digest: str, expected_size: int) -> None:
        actual = sha256_text(data)
        if len(data) != expected_size or actual != expected_digest:
            raise ObjectIntegrityError(
                "content-addressed object failed integrity verification",
                details={
                    "expected_digest": expected_digest,
                    "actual_digest": actual,
                    "expected_size": expected_size,
                    "actual_size": len(data),
                },
            )

    @staticmethod
    def _fsync_file(path: Path) -> None:
        try:
            descriptor = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            return  # removed by gc; nothing refers to it
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


@dataclass(frozen=True, slots=True)
class Garbage:
    """What a collection found (and, when deleting, removed)."""

    objects: int
    """Objects held that no kept object is or uses."""
    bytes: int
    """Bytes of the files that go: pages, index nodes, indexes and the temporaries
    of unfinished writes."""


class ObjectWriter:
    """Writes one object page by page; see `LocalObjectStore.writer`.

    Each full page is fsynced and published as soon as the next byte arrives;
    the last page, the nodes and the index at `commit`. A failed or aborted
    write leaves at most complete, content-addressed pages, which collection
    removes.
    """

    def __init__(
        self,
        store: LocalObjectStore,
        media_type: str | None,
        *,
        background: bool = False,
    ) -> None:
        self._store = store
        self._media_type = media_type
        self._background: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(1, thread_name_prefix="awere-object-page")
            if background
            else None
        )
        self._publishing: list[Future[None]] = []
        self._whole = hashlib.sha256()
        self._size = 0
        self._pages: list[bytes] = []
        self._page: BinaryIO | None = None
        self._page_path: Path | None = None
        self._page_hasher = hashlib.sha256()
        self._page_fill = 0
        self._closed = False

    @property
    def size(self) -> int:
        """Bytes written so far."""
        return self._size

    def _open_page(self) -> BinaryIO:
        descriptor, name = tempfile.mkstemp(prefix="page-", dir=self._store._temporary)
        try:
            os.fchmod(descriptor, 0o600)
        except OSError:
            pass
        self._page_path = Path(name)
        self._page = os.fdopen(descriptor, "wb")
        self._page_hasher = hashlib.sha256()
        self._page_fill = 0
        return self._page

    def _close_page(self, *, sync: bool) -> tuple[Path, str, int]:
        page, path = self._page, self._page_path
        assert page is not None and path is not None
        page.flush()
        if sync:
            os.fsync(page.fileno())
        page.close()
        self._page = self._page_path = None
        return path, self._page_hasher.hexdigest(), self._page_fill

    def write(self, data: bytes | bytearray | memoryview) -> None:
        """Append bytes to the object."""
        if self._closed:
            raise ValueError("the object writer is closed")
        view = memoryview(data).cast("B")
        if self._size + len(view) > max_object_bytes():
            self.abort()
            raise ObjectIntegrityError(
                "object exceeds the largest object size of the store (512 GiB)"
            )
        while view:
            if self._page is not None and self._page_fill == PAGE_BYTES:
                self._full_page()
            page = self._page if self._page is not None else self._open_page()
            take = min(len(view), PAGE_BYTES - self._page_fill)
            part = view[:take]
            page.write(part)
            self._page_hasher.update(part)
            self._whole.update(part)
            self._page_fill += take
            self._size += take
            view = view[take:]

    def sync(self) -> None:
        """Make the bytes written so far durable without publishing the object: the
        page in progress is flushed and fsynced (full pages are fsynced when the next
        page begins). Streamed reply bodies use this writer (S7 7.7.1)."""
        if self._closed:
            raise ValueError("the object writer is closed")
        if self._page is not None:
            self._page.flush()
            os.fsync(self._page.fileno())

    def _full_page(self) -> None:
        """Publish the full page in progress: here, or in the background worker."""
        if self._background is None:
            path, page_hex, size = self._close_page(sync=True)
            self._store._publish_page(path, page_hex, size)
        else:
            path, page_hex, size = self._close_page(sync=False)
            self._publishing.append(
                self._background.submit(self._publish_later, path, page_hex, size)
            )
        self._pages.append(bytes.fromhex(page_hex))

    def _publish_later(self, path: Path, page_hex: str, size: int) -> None:
        try:
            self._store._fsync_file(path)
            self._store._publish_page(path, page_hex, size)
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def _published(self) -> None:
        """Wait for the pages published in the background; raise the first failure."""
        if self._background is None:
            return
        try:
            for future in self._publishing:
                future.result()
        finally:
            self._publishing.clear()
            self._background.shutdown(wait=True)
            self._background = None

    def commit(
        self, *, digest: str | None = None, size: int | None = None
    ) -> CitedObjectReference:
        """Publish the object and return its reference, as `put` does.

        Raises:
            ObjectIntegrityError: the bytes differ from the expected `digest` or
                `size`; the object is not published.
        """
        if self._closed:
            raise ValueError("the object writer is closed")
        try:
            self._published()
        except BaseException:
            self.abort()
            raise
        hex_digest = self._whole.hexdigest()
        actual = f"sha256:{hex_digest}"
        if (digest is not None and digest != actual) or (
            size is not None and size != self._size
        ):
            self.abort()
            raise ObjectIntegrityError(
                "object bytes differ from their reference",
                details={
                    "expected_digest": digest,
                    "actual_digest": actual,
                    "expected_size": size,
                    "actual_size": self._size,
                },
            )
        store = self._store
        if self._page is None:
            self._open_page()
        cited_object = CitedObjectReference(
            OBJECT_SCHEME,
            actual,
            digest=actual,
            media_type=self._media_type,
            size=self._size,
        )
        try:
            if not self._pages and self._size <= ROW_BYTES:
                # A row: the spooled bytes, read back and checked.
                path, _, _ = self._close_page(sync=False)
                data = path.read_bytes()
                path.unlink(missing_ok=True)
                store._verify_bytes(data, actual, self._size)
                store._add(bytes.fromhex(hex_digest), data)
            elif not self._pages:
                # One page: the object is this blob, published as `put` does.
                path, _, _ = self._close_page(sync=True)
                store._place(path, cited_object)
            else:
                path, page_hex, page_size = self._close_page(sync=True)
                store._publish_page(path, page_hex, page_size)
                self._pages.append(bytes.fromhex(page_hex))
                store._publish_large(hex_digest, self._pages)
        finally:
            self._closed = True
            self._discard()
        return cited_object

    def abort(self) -> None:
        """Discard the object; complete pages already published stay as garbage."""
        self._closed = True
        try:
            self._published()
        except Exception:  # noqa: BLE001 - discarded anyway
            pass
        self._discard()

    def _discard(self) -> None:
        if self._page is not None:
            self._page.close()
            self._page = None
        if self._page_path is not None:
            self._page_path.unlink(missing_ok=True)
            self._page_path = None

    def __enter__(self) -> ObjectWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        if not self._closed:
            self.abort()


class _StoreReader(ObjectReader):
    """Ranged and streaming reads over the pages of one object."""

    def __init__(
        self, pages_root: Path, digest: str, size: int, layout: list[tuple[str, int]]
    ) -> None:
        self._root = pages_root
        self._digest = digest
        self._size = size
        self._layout = layout
        self._open: tuple[int, int] | None = None

    @property
    def size(self) -> int:
        return self._size

    def _descriptor(self, index: int) -> int:
        if self._open is not None and self._open[0] == index:
            return self._open[1]
        self.close()
        page, page_size = self._layout[index]
        try:
            descriptor = os.open(
                self._root / ("sha256-" + page), os.O_RDONLY | os.O_NOFOLLOW
            )
        except FileNotFoundError:
            raise ObjectNotFoundError(
                "an object page is missing",
                details={"digest": self._digest, "page": f"sha256:{page}"},
            ) from None
        except OSError as error:
            raise ObjectIntegrityError(
                "an object page cannot be opened",
                details={"digest": self._digest, "page": f"sha256:{page}"},
            ) from error
        value = os.fstat(descriptor)
        if not stat.S_ISREG(value.st_mode) or value.st_size != page_size:
            os.close(descriptor)
            raise ObjectIntegrityError(
                "an object page differs from its size",
                details={"digest": self._digest, "page": f"sha256:{page}"},
            )
        self._open = (index, descriptor)
        return descriptor

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0:
            raise ValueError("offset and length must not be negative")
        parts = []
        end = min(self._size, offset + length)
        while offset < end:
            index = offset // PAGE_BYTES
            within = offset - index * PAGE_BYTES
            take = min(end - offset, self._layout[index][1] - within)
            data = os.pread(self._descriptor(index), take, within)
            if len(data) != take:
                raise ObjectIntegrityError(
                    "an object page is shorter than its size",
                    details={"digest": self._digest},
                )
            parts.append(data)
            offset += take
        return b"".join(parts)

    def chunks(self, size: int = _READ_CHUNK) -> Iterator[bytes]:
        hasher = hashlib.sha256()
        total = 0
        for index, (_, page_size) in enumerate(self._layout):
            descriptor = self._descriptor(index)
            within = 0
            while within < page_size:
                data = os.pread(descriptor, min(size, page_size - within), within)
                if not data:
                    raise ObjectIntegrityError(
                        "an object page is shorter than its size",
                        details={"digest": self._digest},
                    )
                hasher.update(data)
                within += len(data)
                total += len(data)
                yield data
        self.close()
        actual = f"sha256:{hasher.hexdigest()}"
        if total != self._size or actual != self._digest:
            raise ObjectIntegrityError(
                "content-addressed object failed integrity verification",
                details={"expected_digest": self._digest, "actual_digest": actual},
            )

    def close(self) -> None:
        if self._open is not None:
            os.close(self._open[1])
            self._open = None


def _reference(
    hex_digest: str, size: int, media_type: str | None
) -> CitedObjectReference:
    digest = f"sha256:{hex_digest}"
    return CitedObjectReference(
        OBJECT_SCHEME, digest, digest=digest, media_type=media_type, size=size
    )


def _check_media_type(media_type: str | None) -> None:
    if media_type is not None and (
        not isinstance(media_type, str) or not media_type.strip()
    ):
        raise ValueError("object media type must be nonempty when present")


def _read_regular(path: Path) -> bytes:
    """The bytes of a small store file, opened without following links."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise ObjectNotFoundError(
            "a store file is missing", details={"file": path.name}
        ) from None
    except OSError as error:
        raise ObjectIntegrityError(
            "a store file cannot be opened", details={"file": path.name}
        ) from error
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ObjectIntegrityError(
                "a store file must be regular", details={"file": path.name}
            )
        return stream.read()


def _leftover_temporaries(directory: Path) -> list[tuple[Path, int]]:
    """The regular files in `temporary/` with their sizes (links are not followed)."""
    found: list[tuple[Path, int]] = []
    try:
        with os.scandir(directory) as scanning:
            for entry in scanning:
                try:
                    if entry.is_file(follow_symlinks=False):
                        found.append(
                            (
                                Path(entry.path),
                                entry.stat(follow_symlinks=False).st_size,
                            )
                        )
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        pass
    return sorted(found)


def _blob_size(path: Path) -> int | None:
    try:
        value = os.lstat(path)
    except OSError:
        return None
    return value.st_size if stat.S_ISREG(value.st_mode) else None


def _names(directory: Path) -> list[str]:
    """The digest-named regular files of one store directory."""
    try:
        with os.scandir(directory) as entries:
            return [
                entry.name.removeprefix("sha256-")
                for entry in entries
                if entry.name.startswith("sha256-")
                and _HEX.fullmatch(entry.name.removeprefix("sha256-"))
                and entry.is_file(follow_symlinks=False)
            ]
    except FileNotFoundError:
        return []


def _unchanged(before: tuple, after: tuple) -> bool:
    """Whether two multi-file stamps agree apart from change times."""
    return len(before) == len(after) and all(
        a[:4] == b[:4] for a, b in zip(before, after, strict=True)
    )


__all__ = [
    "Garbage",
    "LocalObjectStore",
    "MAX_NODES",
    "MAX_OBJECT_BYTES",
    "NODE_PAGES",
    "OBJECT_SCHEME",
    "ObjectWriter",
    "PAGE_BYTES",
    "ROW_BYTES",
    "max_object_bytes",
    "page_count",
]
