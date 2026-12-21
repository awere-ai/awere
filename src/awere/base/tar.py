"""A POSIX tar of regular files, written deterministically and read strictly, and the
regular files of a directory tree opened without following links (spec S2 2.3).

A bundle (and a data part, and `conformance-objects.tar`) is a POSIX tar (pax) of regular
files and directories, written deterministically: entries sorted by path, relative UTF-8
paths without `.`, `..` or empty segments, mode 0755 for an executable file and for every
directory and 0644 for any other file, mtime 0, uid and gid 0 and no user or group names.
The `.tar.gz` form is the same tar compressed with gzip (header mtime 0, no file name).

`write_tar` writes that form; `TarReader` reads a tar strictly: it refuses any other
entry type, an unsafe path, a duplicate path, a file below a file, an empty directory
(no digest covers it) and a mode it does not expect. It does not require the writer's
order, times or owners, so a tar written by another tool reads the same.
"""

from __future__ import annotations

import errno
import gzip
import io
import os
import re
import stat
import tarfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any, BinaryIO, Self, cast

from awere.base.limits import SIZE_FIX, max_decoded_bytes, size_limit_reason

EXECUTABLE_MODE = 0o755


FILE_MODE = 0o644


DIRECTORY_MODE = 0o755


CHUNK = 1 << 20


class BundleError(ValueError):
    """A tar that is not in the bundle form, or a source that cannot become one.

    `code` is the refusal code: `bundle_entry_invalid` for an entry the form does not
    allow, `bundle_unreadable` for a file that is not a tar at all, `source_link_present`
    for a development directory with a link or a special file, `package_invalid` and
    `package_entry_unknown` for the files of either form, `data_part_missing`,
    `data_part_undeclared` and `data_part_empty` for its data parts."""

    def __init__(self, code: str, why: str, fix: str | None = None) -> None:
        super().__init__(why)
        self.code = code
        self.why = why
        self.fix = fix
        """The repair, when the reason alone does not say it (a scenario's fault)."""


def path_problem(path: str) -> str | None:
    """Why `path` is not a bundle path, or None: a relative UTF-8 path of nonempty
    segments, none of them `.` or `..`."""
    if not path:
        return "the path is empty"
    if path.startswith("/"):
        return "the path is absolute"
    if "\0" in path:
        return "the path holds a NUL character"
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return "the path is not UTF-8"
    for segment in path.split("/"):
        if segment in ("", ".", ".."):
            return "the path has an empty, '.' or '..' segment"
    return None


@dataclass(frozen=True, slots=True)
class TreeFile:
    """A regular file that `source_entries` listed below a directory, by its path
    below `root`, with the identity (`st_dev`, `st_ino`) and executable bit it had.
    `open` reaches it through no link and checks that it is still that file."""

    root: Path
    path: str
    device: int
    inode: int
    executable: bool

    def open(self) -> BinaryIO:
        """The file, opened read-only through no link at any segment below `root`.

        Raises:
            BundleError: a segment is a link or not a directory, or the file is not
                regular (`source_link_present`); it is no longer the file that was
                listed (`bundle_unreadable`).
            OSError: it cannot be opened.
        """
        stream = open_beneath(self.root, self.path)
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != (self.device, self.inode) or bool(
            info.st_mode & stat.S_IXUSR
        ) != self.executable:
            stream.close()
            raise BundleError(
                "bundle_unreadable",
                f"{self.root.joinpath(*self.path.split('/'))} changed while it was"
                " read",
            )
        return stream


@dataclass(frozen=True, slots=True)
class Entry:
    """A file to write into a tar: its bundle path, whether it is executable, and its
    bytes or the file that holds them (a listed file, or a path opened through no link
    at its last segment)."""

    path: str
    executable: bool
    source: Path | bytes | TreeFile


def _info(name: str, kind: bytes, mode: int, size: int = 0) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode
    info.size = size
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def write_tar(
    stream: BinaryIO, entries: Iterable[Entry], *, compress: bool = False
) -> None:
    """Write `entries` as a tar in the bundle form to `stream`, with a directory entry
    for every directory that holds a file; gzip-compressed with `compress`.

    Raises:
        BundleError: a path is not a bundle path, appears twice, or lies below a file.
    """
    files: dict[str, Entry] = {}
    for entry in entries:
        problem = path_problem(entry.path)
        if problem is not None:
            raise BundleError("bundle_entry_invalid", f"{entry.path!r}: {problem}")
        if entry.path in files:
            raise BundleError("bundle_entry_invalid", f"{entry.path} appears twice")
        files[entry.path] = entry
    directories = {
        "/".join(path.split("/")[:end])
        for path in files
        for end in range(1, path.count("/") + 1)
    }
    clash = sorted(directories & set(files))
    if clash:
        raise BundleError(
            "bundle_entry_invalid", f"{clash[0]} is both a file and a directory"
        )
    target: BinaryIO = stream
    compressed: gzip.GzipFile | None = None
    if compress:
        compressed = gzip.GzipFile(
            filename="", mode="wb", compresslevel=9, fileobj=stream, mtime=0
        )
        target = cast(BinaryIO, compressed)
    with tarfile.open(
        fileobj=target, mode="w", format=tarfile.PAX_FORMAT, encoding="utf-8"
    ) as archive:
        for path in sorted(directories | set(files)):
            entry = files.get(path)
            if entry is None:
                archive.addfile(_info(path, tarfile.DIRTYPE, DIRECTORY_MODE))
                continue
            mode = EXECUTABLE_MODE if entry.executable else FILE_MODE
            if isinstance(entry.source, bytes):
                data = entry.source
                archive.addfile(
                    _info(path, tarfile.REGTYPE, mode, len(data)), io.BytesIO(data)
                )
            else:
                with _open_source(entry.source) as handle:
                    size = os.fstat(handle.fileno()).st_size
                    archive.addfile(_info(path, tarfile.REGTYPE, mode, size), handle)
    if compressed is not None:
        compressed.close()


def write_tar_file(
    path: Path, entries: Iterable[Entry], *, compress: bool = False
) -> None:
    """`write_tar` into the new file `path` (mode 0644)."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(descriptor, "wb") as stream:
        write_tar(stream, entries, compress=compress)


def _open_source(source: Path | TreeFile) -> BinaryIO:
    return source.open() if isinstance(source, TreeFile) else open_regular(source)


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def _not_regular(path: Path) -> BundleError:
    return BundleError(
        "source_link_present",
        f"{path} is a symbolic link or a special file; a bundle holds regular files"
        " and directories only",
    )


def _unreadable(path: Path, error: OSError) -> BundleError:
    return BundleError(
        "bundle_unreadable", f"{path} cannot be read: {error.strerror or error}"
    )


def _open_directory(name: str | Path, parent: int | None, shown: Path) -> int:
    """A descriptor of the directory `name` (below the directory `parent`), never
    reached through a link."""
    try:
        return os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise _not_regular(shown) from None
        raise


def open_beneath(root: Path, path: str) -> BinaryIO:
    """The regular file `path` (a relative path with `/`) below the directory `root`,
    opened read-only. No segment, `root` included, may be a link.

    Raises:
        BundleError: a segment is a link or not a directory, or the file is not a
            regular file (`source_link_present`).
        OSError: it cannot be opened.
    """
    parts = path.split("/")
    shown = root
    directory = _open_directory(root, None, shown)
    try:
        for part in parts[:-1]:
            shown = shown / part
            child = _open_directory(part, directory, shown)
            os.close(directory)
            directory = child
        shown = shown / parts[-1]
        try:
            descriptor = os.open(parts[-1], _FILE_FLAGS, dir_fd=directory)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise _not_regular(shown) from None
            raise
    finally:
        os.close(directory)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise _not_regular(shown)
    os.set_blocking(descriptor, True)
    return os.fdopen(descriptor, "rb")


def source_entries(
    root: Path, keep: Callable[[str, bool], bool] | None = None, *, below: str = ""
) -> list[Entry]:
    """The files below the directory `root` as entries, with the executable bit of
    each (its owner may execute it). `keep(path, is_directory)` leaves out a file, or a
    directory with everything below it, when it returns False (a link that it leaves
    out is never opened). Empty directories are not entries. With `below` (a relative
    path with `/`), the files below that directory of `root`, by their paths in it.

    The walk holds a descriptor of each directory and opens the next one below it,
    never through a link; each entry's source is a `TreeFile`, which is opened the same
    way and checked to be the file that was listed. Nothing that cannot be read is
    skipped.

    Raises:
        BundleError: `source_link_present` for a symbolic link or a special file;
            `bundle_entry_invalid` for a name that is not UTF-8; `bundle_unreadable`
            for a directory or file that cannot be read.
    """
    found: list[Entry] = []
    start = root.joinpath(*below.split("/")) if below else root
    base = below + "/" if below else ""

    def walk(directory: int, prefix: str) -> None:
        here = start.joinpath(*prefix.split("/")[:-1]) if prefix else start
        try:
            names = sorted(os.listdir(directory))
        except OSError as error:
            raise _unreadable(here, error) from None
        for name in names:
            path = _utf8(prefix + name)
            shown = here / name
            try:
                mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
            except OSError as error:
                raise _unreadable(shown, error) from None
            is_directory = stat.S_ISDIR(mode)
            if keep is not None and not keep(path, is_directory):
                continue
            if is_directory:
                try:
                    child = _open_directory(name, directory, shown)
                except OSError as error:
                    raise _unreadable(shown, error) from None
                try:
                    walk(child, path + "/")
                finally:
                    os.close(child)
            elif stat.S_ISREG(mode):
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                executable = bool(info.st_mode & stat.S_IXUSR)
                source = TreeFile(
                    root, base + path, info.st_dev, info.st_ino, executable
                )
                found.append(Entry(path, executable, source))
            else:
                raise _not_regular(shown)

    try:
        top = _open_directory(root, None, root)
    except OSError as error:
        raise _unreadable(root, error) from None
    try:
        shown = root
        for part in below.split("/") if below else ():
            shown = shown / part
            try:
                child = _open_directory(part, top, shown)
            except OSError as error:
                raise _unreadable(shown, error) from None
            os.close(top)
            top = child
        walk(top, "")
    finally:
        os.close(top)
    return sorted(found, key=lambda entry: entry.path)


def _utf8(path: str) -> str:
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise BundleError(
            "bundle_entry_invalid",
            f"{path.encode('utf-8', 'surrogateescape')!r} is not a UTF-8 name",
        ) from None
    return path


@dataclass(frozen=True, slots=True)
class Member:
    """A regular file of a tar in the bundle form."""

    path: str
    executable: bool
    size: int
    info: tarfile.TarInfo


@dataclass(slots=True)
class TarBudget:
    """Local limits shared across the package parts of one inventory."""

    max_entries: int = 1_000_000
    max_depth: int = 200
    max_bytes: int = field(default_factory=max_decoded_bytes.get)
    max_extensions: int = 16
    max_extension_bytes: int = 1 << 20
    max_tar_bytes: int = field(default_factory=max_decoded_bytes.get)
    max_metadata: int = 256 << 20
    tar_bytes: int = 0
    metadata: int = 0
    entries: int = 0
    decoded: int = 0

    def charge(self, size: int) -> None:
        if size < 0:
            raise BundleError("bundle_entry_invalid", "negative tar member size")
        self.decoded += size
        if self.decoded > self.max_bytes:
            raise BundleError(
                "package_too_large",
                size_limit_reason("decoded package bytes", self.max_bytes),
                SIZE_FIX,
            )

    def charge_tar(self, size: int, *, what: str = "decoded package tar bytes") -> None:
        # Count padding, hidden records and bytes after the tar end marker too.
        self.tar_bytes += size
        if self.tar_bytes > self.max_tar_bytes:
            raise BundleError(
                "package_too_large",
                size_limit_reason(what, self.max_tar_bytes),
                SIZE_FIX,
            )

    def charge_metadata(self, size: int) -> None:
        self.metadata += size
        if self.metadata > self.max_metadata:
            raise BundleError(
                "package_too_large", f"tar metadata exceeds {self.max_metadata} bytes"
            )

    def header(self) -> None:
        self.entries += 1
        if self.entries > self.max_entries:
            raise BundleError(
                "package_too_large", f"tar entries exceed {self.max_entries}"
            )


_PAX_TYPES = (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE)
_PAX_RECORD = re.compile(rb"([0-9]+) ([^=]+)=")


def _reject_sparse_pax(stream: BinaryIO, size: int) -> None:
    # Read the same bounded blocks as tarfile and rewind before it processes them.
    # Some sparse formats tell tarfile to read maps from the file body itself.
    offset = stream.tell()
    padded = (size + tarfile.BLOCKSIZE - 1) // tarfile.BLOCKSIZE * tarfile.BLOCKSIZE
    data = stream.read(padded)
    stream.seek(offset)
    if len(data) != padded:
        raise BundleError("bundle_unreadable", "truncated PAX header")
    if b" GNU.sparse." not in data:
        return
    # Honor record lengths so a sparse-looking string in a PAX value is harmless.
    pos = 0
    while match := _PAX_RECORD.match(data, pos):
        length, key = match.groups()
        if key.startswith(b"GNU.sparse."):
            raise BundleError("bundle_entry_invalid", "sparse tar member")
        try:
            end = pos + int(length)
        except ValueError:
            end = pos
        if not match.end() < end <= len(data) or data[end - 1] != 10:
            raise BundleError("bundle_unreadable", "invalid PAX record length")
        pos = end


def _bounded_info(budget: TarBudget, stream: BinaryIO) -> type[tarfile.TarInfo]:
    # tarfile consumes extended headers internally before yielding a member.
    consecutive = 0
    global_bytes = 0

    class Header(tarfile.TarInfo):
        checked = False

        @classmethod
        def frombuf(cls, buf: bytes | bytearray, encoding: str, errors: str) -> Self:
            info = super().frombuf(buf, encoding, errors)
            return info if hasattr(tarfile.TarInfo, "_frombuf") else cls.check(info)

        # 3.13+ and patched builds of 3.12 call this directly from the reader.
        @classmethod
        def _frombuf(cls, *args: Any, **kwargs: Any) -> Self:
            return cls.check(super()._frombuf(*args, **kwargs))  # ty: ignore[unresolved-attribute]

        @classmethod
        def check(cls, info: Self) -> Self:
            nonlocal consecutive, global_bytes
            budget.header()
            if info.size < 0:
                raise BundleError("bundle_entry_invalid", "negative tar member size")
            # tarfile copies global PAX metadata into subsequent members.
            budget.charge_metadata(global_bytes)
            if info.type in (
                *_PAX_TYPES,
                tarfile.GNUTYPE_LONGNAME,
                tarfile.GNUTYPE_LONGLINK,
            ):
                consecutive += 1
                if consecutive > budget.max_extensions:
                    raise BundleError(
                        "package_too_large",
                        f"more than {budget.max_extensions} consecutive tar extensions",
                    )
                if info.size > budget.max_extension_bytes:
                    raise BundleError(
                        "package_too_large",
                        f"tar extension exceeds {budget.max_extension_bytes} bytes",
                    )
                budget.charge(info.size)
                budget.charge_metadata(info.size)
                if info.type in _PAX_TYPES:
                    _reject_sparse_pax(stream, info.size)
                if info.type == tarfile.XGLTYPE:
                    global_bytes += info.size
            else:
                consecutive = 0
            if info.type == tarfile.GNUTYPE_SPARSE:
                raise BundleError("bundle_entry_invalid", "sparse tar member")
            info.checked = True
            return info

    return Header


class TarReader:
    """A tar in the bundle form, read strictly (see the module docstring).

    `members` are its regular files sorted by path. `chunks(member)` yields the bytes
    of one file. The reader works from any seekable binary stream; the stream stays
    the caller's.

    Raises:
        BundleError: the tar is unreadable or not in the bundle form.
    """

    def __init__(
        self,
        stream: BinaryIO,
        *,
        compressed: bool,
        budget: TarBudget | None = None,
        spool_directory: Path = Path("."),
    ) -> None:
        self._budget = budget or TarBudget()
        self._resources = ExitStack()
        try:
            if compressed:
                # A backwards seek on GzipFile would replay the prefix per file.
                spool = self._resources.enter_context(
                    SpooledTemporaryFile(max_size=8 * CHUNK, dir=str(spool_directory))
                )
                with gzip.GzipFile(fileobj=stream, mode="rb") as source:
                    while chunk := source.read(
                        min(
                            CHUNK,
                            self._budget.max_tar_bytes - self._budget.tar_bytes + 1,
                        )
                    ):
                        self._budget.charge_tar(len(chunk))
                        spool.write(chunk)
                spool.seek(0)
                stream = cast(BinaryIO, spool)
            else:
                start = stream.tell()
                self._budget.charge_tar(stream.seek(0, os.SEEK_END) - start)
                stream.seek(start)
            self._tar = self._resources.enter_context(
                tarfile.open(
                    fileobj=stream,
                    tarinfo=_bounded_info(self._budget, stream),
                    mode="r:",
                    encoding="utf-8",
                    errors="strict",
                )
            )
            self.members = self._scan()
        except (
            tarfile.TarError,
            OSError,
            EOFError,
            UnicodeDecodeError,
            zlib.error,
        ) as error:
            self.close()
            raise BundleError(
                "bundle_unreadable", f"not a readable tar: {error}"
            ) from None
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> TarReader:
        return self

    def __exit__(self, *unused: object) -> None:
        self.close()

    def close(self) -> None:
        self._resources.close()

    def _scan(self) -> list[Member]:
        files: dict[str, Member] = {}
        directories: set[str] = set()
        for info in self._tar:
            if not getattr(info, "checked", False):
                raise BundleError(
                    "bundle_unreadable",
                    "this Python's tarfile bypassed the header limits",
                )
            if info.issparse():
                raise BundleError("bundle_entry_invalid", "sparse tar member")
            self._budget.charge(info.size)
            name = info.name
            self._budget.charge_metadata(len(name.encode("utf-8")))
            if name.count("/") >= self._budget.max_depth:
                raise BundleError(
                    "package_too_large",
                    f"tar path depth exceeds {self._budget.max_depth}",
                )
            problem = path_problem(name)
            if problem is not None:
                raise BundleError("bundle_entry_invalid", f"{name!r}: {problem}")
            if name in files or name in directories:
                raise BundleError("bundle_entry_invalid", f"{name} appears twice")
            mode = info.mode & 0o7777
            if info.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
                if mode not in (EXECUTABLE_MODE, FILE_MODE):
                    raise BundleError(
                        "bundle_entry_invalid",
                        f"{name} has mode {mode:04o}; a file has 0755 or 0644",
                    )
                files[name] = Member(name, mode == EXECUTABLE_MODE, info.size, info)
            elif info.type == tarfile.DIRTYPE:
                if mode != DIRECTORY_MODE:
                    raise BundleError(
                        "bundle_entry_invalid",
                        f"the directory {name} has mode {mode:04o}, not 0755",
                    )
                directories.add(name)
            else:
                raise BundleError(
                    "bundle_entry_invalid",
                    f"{name} is a link or a special entry; a bundle holds regular"
                    " files and directories only",
                )
        for path in files:
            parent = path.rpartition("/")[0]
            while parent:
                if parent in files:
                    raise BundleError(
                        "bundle_entry_invalid",
                        f"{parent} is a file and holds other entries",
                    )
                directories.discard(parent)
                parent = parent.rpartition("/")[0]
        empty = sorted(directories)
        if empty:
            raise BundleError(
                "bundle_entry_invalid",
                f"the directory {empty[0]} holds no file; a bundle has no empty"
                " directories",
            )
        return [files[path] for path in sorted(files)]

    def chunks(self, member: Member) -> Iterator[bytes]:
        """The bytes of `member`, in chunks."""
        try:
            handle = self._tar.extractfile(member.info)
            if handle is None:
                raise BundleError("bundle_unreadable", f"{member.path} cannot be read")
            with handle:
                remaining = member.size
                while remaining:
                    chunk = handle.read(min(CHUNK, remaining))
                    if not chunk:
                        raise BundleError(
                            "bundle_unreadable", f"{member.path} is truncated"
                        )
                    remaining -= len(chunk)
                    yield chunk
        except (tarfile.TarError, OSError, EOFError, zlib.error) as error:
            raise BundleError(
                "bundle_unreadable", f"{member.path} cannot be read: {error}"
            ) from None

    def read(self, member: Member) -> bytes:
        return b"".join(self.chunks(member))


def open_regular(path: Path) -> BinaryIO:
    """Open a regular file for reading, never through a link."""
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    return os.fdopen(descriptor, "rb")
