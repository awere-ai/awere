"""The walk of a declared directory, from outside, at a call boundary (S7 7.11.1).

Nothing here trusts the tree, and a process of the component may still be running:

- every step is `openat` on the descriptor of the parent, with `O_PATH | O_NOFOLLOW`, so
  that no link is followed, `..` is never used and a swap of a parent changes nothing;
- `fstat` on that descriptor decides what the entry is. Only a regular file or a
  directory is reopened, through the descriptor and not by name, with `O_NONBLOCK`, and
  checked to be the same inode. An entry swapped for a FIFO is therefore held as a FIFO
  or read as the file it was, and nothing can block the capturer; a lease on a file
  answers `EWOULDBLOCK` instead of holding the open;
- a name that is not UTF-8 is kept as the tree's escape of its bytes
  (`awere.schemas.documents.name_text`); a socket is recorded as a node without content,
  and a device is refused.

Capture is **detection, not a freeze**. Component code is idle at a call boundary, which
is what makes the tree a snapshot, and nothing enforces it. A file that changes size,
modification time, change time or inode during its read, and a directory whose entries
change during the walk, fail the capture with `capture_torn`. A write within one tick of
the clock can pass unseen.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import stat
from collections.abc import Iterator, Sequence
from typing import cast

from awere.base.lock.defaults import DIRECTORY_BYTES
from awere.directories.tree import (
    CAPTURE_REFUSED,
    CAPTURE_TORN,
    FILE_MEDIA_TYPE,
    DirectoryRefused,
    Node,
    PathBudget,
    Place,
    Publisher,
    reference_document,
    refuse_outward,
    store_directory,
)
from awere.schemas.documents import (
    TREE_MAX_DEPTH,
    TREE_MAX_ENTRIES,
    TREE_MAX_TARGET,
    TREE_MODE_BITS,
    TREE_ROOT,
    name_text,
)
from awere.values.common import CitedObjectReference
from awere.values.errors import ObjectIntegrityError

CHUNK = 1024 * 1024
"""What one read takes; a file of up to this size goes to the store as bytes."""
_RACED = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ESTALE, errno.EWOULDBLOCK)
"""What a step answers when an entry changed under it, a held lease among them."""

type Signature = tuple[int, int, int, int, int, int]


def _signature(info: os.stat_result) -> Signature:
    """What may not change while a capture holds an entry. Access time is left out,
    because the capture itself moves it."""
    return (
        info.st_mode,
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _torn(path: str, what: str) -> DirectoryRefused:
    return DirectoryRefused(
        CAPTURE_TORN,
        f"{path!r} {what} during the capture: something still runs at the call boundary",
    )


def _refused(path: str, what: str) -> DirectoryRefused:
    return DirectoryRefused(CAPTURE_REFUSED, f"{path!r} {what}")


def _failed(path: str, error: OSError) -> DirectoryRefused:
    if error.errno in _RACED:
        return _torn(path, "changed")
    return _refused(path, f"cannot be read ({os.strerror(error.errno or 0)})")


class _StoreFailed(Exception):
    """The store's own disk failed: no fault of the tree, so no `OSError` of a step."""


@contextlib.contextmanager
def _storing() -> Iterator[None]:
    try:
        yield
    except OSError as error:
        raise _StoreFailed from error


def _hold(name: str, parent: int) -> int:
    """A descriptor of the entry itself, of any kind: it cannot block, opens nothing and
    follows nothing."""
    return os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)


def reopen(held: int, flags: int) -> int:
    """Open the inode that `held` is, whatever its name is now."""
    return os.open(f"/proc/self/fd/{held}", flags | os.O_NONBLOCK | os.O_CLOEXEC)


def _same_inode(path: str, held: os.stat_result, opened: os.stat_result) -> None:
    if _signature(held) != _signature(opened):
        raise _torn(path, "changed")


def kind_of(mode: int) -> str:
    """The node kind of a file mode. A socket is kept as a node without content, and a
    device has no kind: it is a route out of a sandbox."""
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISLNK(mode):
        return "link"
    if stat.S_ISFIFO(mode):
        return "fifo"
    return "socket" if stat.S_ISSOCK(mode) else "device"


class Budget:
    """The bytes of regular files that the captures of one instance may keep together.

    A file counts by its size, which for a sparse file is the size it reads as: the
    walk reads and hashes all of it. The size is taken before the first read, so that a
    file past the limit is refused without being read."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.spent = 0

    def spend(self, path: str, size: int) -> None:
        self.spent += size
        if self.spent > self.limit:
            raise _refused(
                path,
                f"takes the files of the snapshot directories past {self.limit} bytes"
                " (`options.snapshot_directory_bytes`)",
            )


class _Walk:
    def __init__(
        self, objects: Publisher, credentials: Sequence[bytes], budget: Budget
    ) -> None:
        self.budget = budget
        self.objects = objects
        self.credentials = [value for value in credentials if value]
        self.links: list[Node] = []
        self.entries = 0
        self.paths = PathBudget(CAPTURE_REFUSED)

    def _clean(self, raw: bytes) -> None:
        """A name and a link's text are persisted too: they hold no granted credential.
        The message does not repeat them."""
        if any(secret in raw for secret in self.credentials):
            raise DirectoryRefused(
                CAPTURE_REFUSED,
                "a name in a snapshot directory holds a granted credential, and"
                " credentials are never persisted",
            )

    def _scan(
        self, descriptor: int, path: str, expected: dict[str, int] | None = None
    ) -> dict[str, int]:
        listed: dict[str, int] = {}
        prefix = 0 if path == TREE_ROOT else len(path.encode("utf-8")) + 1
        with os.scandir(descriptor) as entries:
            for entry in entries:
                name, inode = entry.name, entry.inode()
                if expected is not None:
                    if expected.get(name) != inode:
                        raise _torn(path, "changed its entries")
                else:
                    self.entries += 1
                    if self.entries > TREE_MAX_ENTRIES:
                        raise _refused(
                            path,
                            f"takes the snapshot directory past {TREE_MAX_ENTRIES} entries",
                        )
                    self.paths.spend(
                        prefix + len(name_text(os.fsencode(name)).encode("utf-8"))
                    )
                listed[name] = inode
        return listed

    def directory(
        self, descriptor: int, path: str, depth: int, mode: int
    ) -> CitedObjectReference:
        """Walk an open directory and store its tree, whose subtrees are stored first."""
        before = os.fstat(descriptor)
        listed = self._scan(descriptor, path)
        seen: dict[str, Signature] = {}
        found: list[Node] = []
        for name in sorted(listed):
            raw = os.fsencode(name)
            text = name_text(raw)
            child = text if path == TREE_ROOT else f"{path}/{text}"
            self._clean(raw)
            try:
                held = _hold(name, descriptor)
            except OSError as error:
                raise _failed(child, error) from None
            try:
                info = os.fstat(held)
                seen[name] = _signature(info)
                found.append(self._entry(held, info, child, text, depth))
            except OSError as error:
                raise _failed(child, error) from None
            finally:
                os.close(held)
        self._unchanged(descriptor, path, before, listed, seen)
        with _storing():
            return store_directory(self.objects, mode, found)

    def _unchanged(
        self,
        descriptor: int,
        path: str,
        before: os.stat_result,
        listed: dict[str, int],
        seen: dict[str, Signature],
    ) -> None:
        """Every child is as it was when the walk reached it, and the entries of the
        directory are the same, from the same inodes."""
        if self._scan(descriptor, path, listed) != listed:
            raise _torn(path, "changed its entries")
        if _signature(os.fstat(descriptor)) != _signature(before):
            raise _torn(path, "changed")
        for name, signature in seen.items():
            child = name_text(os.fsencode(name))
            if path != TREE_ROOT:
                child = f"{path}/{child}"
            try:
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            except OSError as error:
                raise _failed(child, error) from None
            if _signature(info) != signature:
                raise _torn(child, "changed")

    def _entry(
        self, held: int, info: os.stat_result, path: str, name: str, depth: int
    ) -> Node:
        kind = kind_of(info.st_mode)
        mode = stat.S_IMODE(info.st_mode) & TREE_MODE_BITS
        if kind == "directory":
            if depth >= TREE_MAX_DEPTH:
                raise _refused(path, f"is deeper than {TREE_MAX_DEPTH} levels")
            inner = reopen(held, os.O_RDONLY | os.O_DIRECTORY)
            try:
                _same_inode(path, info, os.fstat(inner))
                tree = self.directory(inner, path, depth + 1, mode)
            finally:
                os.close(inner)
            return {"name": name, "kind": "directory", "tree": reference_document(tree)}
        if kind == "file":
            return {"name": name, **self._file(held, info, path)}
        if kind == "link":
            raw = os.fsencode(os.readlink("", dir_fd=held))
            target = name_text(raw)
            if len(raw) > TREE_MAX_TARGET:
                raise _refused(path, "is a link with a text too long to keep")
            self._clean(raw)
            self.links.append({"path": path, "kind": "link", "target": target})
            return {"name": name, "kind": "link", "target": target}
        if kind == "fifo":
            return {"name": name, "kind": "fifo", "mode": mode}
        if kind == "socket":
            return {"name": name, "kind": "socket"}
        raise _refused(path, f"is a {kind}; a snapshot directory cannot keep one")

    def _file(self, held: int, info: os.stat_result, path: str) -> Node:
        """The entry of a file but for its name."""
        self.budget.spend(path, info.st_size)
        descriptor = reopen(held, os.O_RDONLY)
        try:
            _same_inode(path, info, os.fstat(descriptor))
            reference = self._content(descriptor, info.st_size, path)
            _same_inode(path, info, os.fstat(descriptor))
        finally:
            os.close(descriptor)
        return {
            "kind": "file",
            "object": {
                "digest": cast(str, reference.digest),
                "size": info.st_size,
                "media_type": FILE_MEDIA_TYPE,
            },
            "mode": stat.S_IMODE(info.st_mode) & TREE_MODE_BITS,
        }

    def _chunks(self, descriptor: int, size: int, path: str) -> Iterator[bytes]:
        """The `size` bytes of a file, never more, whatever a writer appends."""
        offset = 0
        margin = max((len(value) for value in self.credentials), default=1) - 1
        tail = b""
        while offset < size:
            data = os.pread(descriptor, min(CHUNK, size - offset), offset)
            if not data:
                raise _torn(path, "shrank")
            window = tail + data
            if any(secret in window for secret in self.credentials):
                raise DirectoryRefused(
                    CAPTURE_REFUSED,
                    "a file in a snapshot directory holds a granted credential, and"
                    " credentials are never persisted",
                )
            tail = window[-margin:] if margin else b""
            offset += len(data)
            yield data

    def _content(self, descriptor: int, size: int, path: str) -> CitedObjectReference:
        """The object of a file. An object that the store holds is not written again."""
        if size <= CHUNK:
            data = b"".join(self._chunks(descriptor, size, path))
            with _storing():
                return self.objects.put(data, media_type=FILE_MEDIA_TYPE)
        hasher = hashlib.sha256()
        for chunk in self._chunks(descriptor, size, path):
            hasher.update(chunk)
        digest = f"sha256:{hasher.hexdigest()}"
        known = CitedObjectReference(
            "awere-object", digest, digest=digest, media_type=FILE_MEDIA_TYPE, size=size
        )
        with _storing():
            if self.objects.holds(known):
                return known
            writer = self.objects.writer(media_type=FILE_MEDIA_TYPE)
        try:
            for chunk in self._chunks(descriptor, size, path):
                with _storing():
                    writer.write(chunk)
            with _storing():
                return writer.commit(digest=digest, size=size)
        except ObjectIntegrityError:
            raise _torn(path, "changed") from None
        except BaseException:
            writer.abort()
            raise


def _root(place: Place) -> tuple[int, int] | None:
    """Descriptors of the directory: held, and open to read; None when it does not exist."""
    held = os.open(
        place.anchor, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    path = ""
    for part in place.parts:
        path = f"{path}/{part}".removeprefix("/")
        try:
            inner = _hold(part, held)
        except FileNotFoundError:
            os.close(held)
            return None
        except OSError as error:
            os.close(held)
            raise _failed(path, error) from None
        os.close(held)
        held = inner
        if not stat.S_ISDIR(os.fstat(held).st_mode):
            os.close(held)
            raise _refused(path, "is not a directory")
    try:
        return held, reopen(held, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        os.close(held)
        raise _failed(path or TREE_ROOT, error) from None


def capture_tree(
    place: Place,
    objects: Publisher,
    *,
    sandboxed: bool,
    credentials: Sequence[bytes] = (),
    budget: Budget | None = None,
) -> CitedObjectReference:
    """Walk the directory at `place` and store its tree and its files.

    Raises:
        DirectoryRefused: `directory_capture_refused` (it includes `budget` spent), or
            `capture_torn`.
        OSError: the framework's own side failed, such as the store's disk.
    """
    walk = _Walk(objects, credentials, budget or Budget(DIRECTORY_BYTES))
    opened = _root(place)
    if opened is None:
        return store_directory(objects, None, [])
    held, descriptor = opened
    try:
        info = os.fstat(held)
        _same_inode(TREE_ROOT, info, os.fstat(descriptor))
        reference = walk.directory(
            descriptor, TREE_ROOT, 1, stat.S_IMODE(info.st_mode) & TREE_MODE_BITS
        )
    except _StoreFailed as failed:
        raise cast(OSError, failed.__cause__) from None
    except OSError as error:
        raise _failed(TREE_ROOT, error) from None
    finally:
        os.close(descriptor)
        os.close(held)
    refuse_outward(walk.links, sandboxed=sandboxed, code=CAPTURE_REFUSED)
    return reference
