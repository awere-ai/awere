"""Unpacking image layers into a root directory: malicious-input code outside any sandbox.

The rules (S9 9.4.9), each enforced here and tested with a hostile archive:

- Every path component is created, opened and removed relative to a directory file
  descriptor with `O_NOFOLLOW`, one step at a time. A path that meets a symbolic link or
  a non-directory on the way is refused, so no entry can leave the root through a link
  that an earlier entry planted.
- Paths are normalised lexically (`.`, empty parts and a leading `/` are dropped); a `..`
  that would leave the root is refused, as is a path of more than 4096 bytes or 200 parts.
- A whiteout (`.wh.NAME`) and an opaque marker (`.wh..wh..opq`) remove what lower layers
  put there, through the same walk and never what the same layer put there.
- A hard link is made with `linkat` only to a regular file that the walk finds in the
  root; any other target is refused, so an absolute link source cannot name a host file.
- Ownership is the unpacking user's. The setuid, setgid and sticky bits of files go, the
  setgid bit of directories goes, extended attributes (file capabilities) are not applied,
  and character, block and FIFO entries are skipped.
- Directories keep their mode with the owner's read, write and search bits added, so the
  tree can always be walked and removed by its owner.
"""

from __future__ import annotations

import errno
import os
import stat
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import BinaryIO, NoReturn

from awere.image import tar
from awere.image.errors import fail
from awere.image.stream import CHUNK, Budget, Decompressed

MAX_PATH = 4096
MAX_DEPTH = 200
MAX_NAME = 255
MOUNT_POINTS = (b"awere", b"proc", b"dev", b"sys", b"tmp")
"""The empty directories that a sandbox mounts over (S9 9.4.9)."""
WHITEOUT = b".wh."
OPAQUE = b".wh..wh..opq"
_O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(slots=True)
class Stats:
    """What an unpacking did, for the store's record."""

    entries: int = 0
    bytes: int = 0
    skipped_devices: int = 0
    dropped_privilege_bits: int = 0
    whiteouts: int = 0


def _unsafe(why: str) -> NoReturn:
    fail(
        "image_layer_unsafe",
        "unpacking an image layer",
        why,
        "do not use this image: its layer tries to write outside its root or to"
        " make a privilege route",
    )


def normalise(name: bytes) -> tuple[bytes, ...]:
    """The components of an archive path relative to the root, lexically normalised.
    The root itself is the empty tuple."""
    if b"\0" in name:
        _unsafe("an entry name holds a NUL byte")
    if len(name) > MAX_PATH:
        fail(
            "image_layer_malformed",
            "unpacking an image layer",
            f"an entry name of {len(name)} bytes is longer than {MAX_PATH}",
            "use a well-formed image",
        )
    parts: list[bytes] = []
    for part in name.split(b"/"):
        if part in (b"", b"."):
            continue
        if part == b"..":
            if not parts:
                _unsafe(f"the entry {name[:100]!r} leaves the root with `..`")
            parts.pop()
            continue
        if len(part) > MAX_NAME:
            fail(
                "image_layer_malformed",
                "unpacking an image layer",
                f"a name component of {len(part)} bytes is longer than {MAX_NAME}",
                "use a well-formed image",
            )
        parts.append(part)
    if len(parts) > MAX_DEPTH:
        fail(
            "image_layer_malformed",
            "unpacking an image layer",
            f"an entry is {len(parts)} directories deep; the limit is {MAX_DEPTH}",
            "use a well-formed image",
        )
    return tuple(parts)


def check_child(name: bytes) -> None:
    """Check a decoded leaf without normalising away special components."""
    if name in (b"", b".", b"..") or b"/" in name or b"\0" in name:
        _unsafe(f"{name[:100]!r} is not a single child name")


def _stat(name: bytes, dir_fd: int) -> os.stat_result | None:
    check_child(name)
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def remove_tree(name: bytes, parent: int) -> None:
    """Delete `name` below the directory `parent`: a file or link with `unlink`, a
    directory with everything in it, by file descriptor, without following a link and
    without recursion. Mode bits that stop the owner are repaired on the way."""
    check_child(name)
    info = _stat(name, parent)
    if info is None:
        return
    if not stat.S_ISDIR(info.st_mode):
        os.unlink(name, dir_fd=parent)
        return
    stack: list[tuple[bytes, int, list[bytes]]] = []

    def enter(entry: bytes, up: int) -> None:
        check_child(entry)
        fd = os.open(entry, _O_DIR, dir_fd=up)
        os.fchmod(fd, stat.S_IMODE(os.fstat(fd).st_mode) | 0o700)
        stack.append((entry, fd, [os.fsencode(n) for n in os.listdir(fd)]))

    enter(name, parent)
    try:
        while stack:
            entry, fd, pending = stack[-1]
            if not pending:
                stack.pop()
                os.close(fd)
                up = stack[-1][1] if stack else parent
                os.rmdir(entry, dir_fd=up)
                continue
            child_bytes = pending.pop()
            check_child(child_bytes)
            child_info = os.stat(child_bytes, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(child_info.st_mode):
                enter(child_bytes, fd)
            else:
                os.unlink(child_bytes, dir_fd=fd)
    finally:
        for _, fd, _ in stack:
            os.close(fd)


@dataclass(slots=True)
class Unpacker:
    """Applies layers, in order, onto the directory `root` (which must exist and be
    empty at first)."""

    root: bytes
    budget: Budget
    stats: Stats = field(default_factory=Stats)
    _root_fd: int = -1
    _chain: list[tuple[bytes, int]] = field(default_factory=list)

    def __enter__(self) -> Unpacker:
        self._root_fd = os.open(self.root, _O_DIR)
        return self

    def __exit__(self, *_: object) -> None:
        self._drop_chain(0)
        os.close(self._root_fd)

    # -- the walk ---------------------------------------------------------------------

    def _drop_chain(self, keep: int) -> None:
        while len(self._chain) > keep:
            os.close(self._chain.pop()[1])

    def _directory(self, parts: tuple[bytes, ...], create: bool) -> int | None:
        """The descriptor of the directory `parts`, opened component by component with
        `O_NOFOLLOW` below the root, creating what is missing when `create`. It stays
        open in a chain that the next call reuses, so the caller must not close it.
        None: a component is missing and `create` is false."""
        common = 0
        while (
            common < len(self._chain)
            and common < len(parts)
            and self._chain[common][0] == parts[common]
        ):
            common += 1
        self._drop_chain(common)
        for part in parts[common:]:
            check_child(part)
            up = self._chain[-1][1] if self._chain else self._root_fd
            try:
                fd = os.open(part, _O_DIR, dir_fd=up)
            except FileNotFoundError:
                if not create:
                    return None
                os.mkdir(part, 0o700, dir_fd=up)
                fd = os.open(part, _O_DIR, dir_fd=up)
                os.fchmod(fd, 0o755)
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    _unsafe(
                        f"the path component {part[:100]!r} is a symbolic link or a"
                        " file where a directory is needed"
                    )
                raise
            self._chain.append((part, fd))
        return self._chain[-1][1] if self._chain else self._root_fd

    def apply_layer(self, source: BinaryIO, kind: str) -> str:
        """Unpack one layer, `kind` being `tar`, `gzip` or `zstd`. Returns the digest of
        the decompressed bytes (the layer's diff id)."""
        # Scan the lower view first. Bound the second pass by exactly the work
        # of the first, without charging the image budget twice.
        before = self.budget.bytes, self.budget.entries
        scan = Decompressed(source, kind, self.budget)
        # Parent removals precede nested markers even when a lower parent
        # is a file. Spool long lists so hostile names cannot fill memory.
        with ExitStack() as stack:
            markers: dict[int, tempfile.SpooledTemporaryFile[bytes]] = {}
            for entry in tar.entries(scan):
                self.budget.take_entry()
                parts = normalise(entry.name)
                if parts and parts[-1].startswith(WHITEOUT):
                    depth = len(parts)
                    if depth not in markers:
                        markers[depth] = stack.enter_context(
                            tempfile.SpooledTemporaryFile(max_size=65536)
                        )
                    markers[depth].write(len(entry.name).to_bytes(2) + entry.name)
            for depth in sorted(markers):
                spool = markers[depth]
                spool.seek(0)
                while length := spool.read(2):
                    parts = normalise(spool.read(int.from_bytes(length)))
                    self._whiteout(parts, parts[-1])
        self._drop_chain(0)

        source.seek(0)
        limit = Budget(self.budget.bytes - before[0], self.budget.entries - before[1])
        stream = Decompressed(source, kind, limit)
        for entry in tar.entries(stream):
            limit.take_entry()
            self.stats.entries += 1
            self._apply(entry)
        self._drop_chain(0)
        if scan.diff_id != stream.diff_id:
            _unsafe("the layer changed while it was being unpacked")
        return stream.diff_id

    def _apply(self, entry: tar.Entry) -> None:
        parts = normalise(entry.name)
        if entry.kind in (tar.CHAR, tar.BLOCKDEV, tar.FIFO):
            self.stats.skipped_devices += 1
            return
        if not parts:
            if entry.kind != tar.DIRECTORY:
                _unsafe("an entry other than a directory names the root")
            return
        base = parts[-1]
        if base.startswith(WHITEOUT):
            return
        parent = self._directory(parts[:-1], create=True)
        assert parent is not None
        if entry.kind == tar.DIRECTORY:
            self._directory_entry(base, parent, entry)
        else:
            remove_tree(base, parent)
            if entry.kind == tar.FILE:
                self._file(base, parent, entry)
            elif entry.kind == tar.SYMLINK:
                self._symlink(base, parent, entry)
            elif entry.kind == tar.HARDLINK:
                self._hardlink(base, parent, entry)

    def _mode(self, mode: int, *, directory: bool) -> int:
        kept = mode & 0o7777
        if kept & (stat.S_ISUID | stat.S_ISGID):
            self.stats.dropped_privilege_bits += 1
        if directory:
            return (kept & (0o777 | stat.S_ISVTX)) | 0o700
        return kept & 0o777

    def _directory_entry(self, name: bytes, parent: int, entry: tar.Entry) -> None:
        check_child(name)
        info = _stat(name, parent)
        if info is not None and not stat.S_ISDIR(info.st_mode):
            remove_tree(name, parent)
            info = None
        if info is None:
            os.mkdir(name, 0o700, dir_fd=parent)
        fd = os.open(name, _O_DIR, dir_fd=parent)
        try:
            os.fchmod(fd, self._mode(entry.mode, directory=True))
        finally:
            os.close(fd)

    def _file(self, name: bytes, parent: int, entry: tar.Entry) -> None:
        check_child(name)
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=parent,
        )
        try:
            while chunk := entry.read(CHUNK):
                view = memoryview(chunk)
                while view:
                    view = view[os.write(fd, view) :]
            os.fchmod(fd, self._mode(entry.mode, directory=False))
            stamp = min(max(entry.mtime, 0), 1 << 36) * 1_000_000_000
            os.utime(fd, ns=(stamp, stamp))
        finally:
            os.close(fd)

    def _symlink(self, name: bytes, parent: int, entry: tar.Entry) -> None:
        check_child(name)
        target = entry.linkname
        if not target or b"\0" in target or len(target) > MAX_PATH:
            fail(
                "image_layer_malformed",
                "unpacking an image layer",
                f"the symbolic link {name[:100]!r} has an empty, too long or NUL target",
                "use a well-formed image",
            )
        os.symlink(target, name, dir_fd=parent)

    def _hardlink(self, name: bytes, parent: int, entry: tar.Entry) -> None:
        check_child(name)
        source = normalise(entry.linkname)
        if not source:
            _unsafe("a hard link names the root")
        holder = self._source_directory(source[:-1])
        try:
            info = _stat(source[-1], holder)
            if info is None:
                _unsafe(
                    f"the hard link {name[:100]!r} names {entry.linkname[:100]!r},"
                    " which is not in the root"
                )
            if not stat.S_ISREG(info.st_mode):
                _unsafe(
                    f"the hard link {name[:100]!r} names {entry.linkname[:100]!r},"
                    " which is not a regular file"
                )
            os.link(
                source[-1],
                name,
                src_dir_fd=holder,
                dst_dir_fd=parent,
                follow_symlinks=False,
            )
        finally:
            os.close(holder)

    def _source_directory(self, parts: tuple[bytes, ...]) -> int:
        """A descriptor of its own for the directory of a link source, found by the same
        step-by-step walk (the chain belongs to the entry being made). The caller closes
        it."""
        fd = os.dup(self._root_fd)
        try:
            for part in parts:
                check_child(part)
                try:
                    inner = os.open(part, _O_DIR, dir_fd=fd)
                except OSError as error:
                    if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
                        _unsafe(
                            f"a hard link source passes through {part[:100]!r}, which"
                            " is not a directory of the root"
                        )
                    raise
                os.close(fd)
                fd = inner
        except BaseException:
            os.close(fd)
            raise
        return fd

    # -- whiteouts --------------------------------------------------------------------

    def _whiteout(self, parts: tuple[bytes, ...], base: bytes) -> None:
        if base == OPAQUE:
            holder = self._directory(parts[:-1], create=False)
            if holder is not None:
                self.stats.whiteouts += 1
                for child in os.listdir(holder):
                    remove_tree(os.fsencode(child), holder)
            return
        if base.startswith(b".wh..wh."):
            return
        victim = base[len(WHITEOUT) :]
        if not victim:
            fail(
                "image_layer_malformed",
                "unpacking an image layer",
                "a whiteout names nothing",
                "use a well-formed image",
            )
        check_child(victim)
        self.stats.whiteouts += 1
        holder = self._directory(parts[:-1], create=False)
        if holder is None:
            return
        remove_tree(victim, holder)

    # -- the end ----------------------------------------------------------------------

    def add_mount_points(self) -> None:
        """Give the root the empty directories of `MOUNT_POINTS` and `/var/tmp` (a
        sandbox cannot make them under a read-only root). A directory of the image stays
        as it is; anything else at the name is replaced. `/var/tmp` is left alone when
        `/var` is not a directory of the image (a link, say)."""
        self._drop_chain(0)
        for name in MOUNT_POINTS:
            self._mount_point(name, self._root_fd)
        info = _stat(b"var", self._root_fd)
        if info is None or stat.S_ISDIR(info.st_mode):
            var = self._directory((b"var",), True)
            assert var is not None
            self._mount_point(b"tmp", var)

    def _mount_point(self, name: bytes, parent: int) -> None:
        check_child(name)
        info = _stat(name, parent)
        if info is not None and stat.S_ISDIR(info.st_mode):
            return
        if info is not None:
            remove_tree(name, parent)
        os.mkdir(name, 0o700, dir_fd=parent)
        mode = 0o1777 if name == b"tmp" else 0o755
        fd = os.open(name, _O_DIR, dir_fd=parent)
        try:
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
