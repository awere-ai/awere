"""Where the bytes of a snapshot live (docs/reference/sdk-state.md, Entries and Records).

The SDK owns the layout of the entries of a snapshot. The bytes that component state
holds outside JSON (`bytes`, `bytearray`, `sdk.Object`, and the files of
`sdk.FileState` and `sdk.DirectoryState`) are *payloads*. This module places them:

- A large payload is an entry of its own, named by its position. An object is the
  payload's bytes exactly, so that AWERE's pages and entry ids see a change in one
  file only. A file is served from the file itself, with no copy.
- The small payloads are packed into a few group entries (a gzip-compressed tar
  with a fixed layout), by a hash of their position, so that a change touches one
  group and one capture stays a few hundred entries however many objects the state
  holds. The group is rebuilt only when its content changed.

It also reads the layout back at a restore, and writes files and folders back to the
directories that the framework gives the component, without ever following a link.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import shutil
import stat
import tarfile
import tempfile
import zlib
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from awere_sdk._errors import AuthorError
from awere_sdk._protocol.constants import MAX_OBJECT_BYTES
from awere_sdk._protocol.filestore import (
    CredentialInFile,
    FileChanged,
    hash_file,
    is_zero,
    open_regular,
    signature_of,
)
from awere_sdk._protocol.objects import HostObjects, ObjectReader
from awere_sdk._protocol.redaction import Redactor
from awere_sdk._state import Payload, StateTypes
from awere_sdk._wire import host_protocol_1 as wire

STANDALONE_BYTES = 1 << 20
"""A payload of at least this size is an entry of its own (if the budget allows)."""
STANDALONE_MAX = 1024
"""At most this many entries of their own per capture: the largest payloads get them."""
GROUP_BYTES = 1 << 20
"""The size that a group of small payloads aims at (before compression): a change
rewrites one group, so groups stay small; the number of groups stays bounded."""
MAX_GROUPS = 256
GROUP_MEDIA_TYPE = "application/gzip"
OBJECT_MEDIA_TYPE = "application/octet-stream"
MAX_NAME_BYTES = 255


def member_id(key: bytes) -> str:
    """The name of a payload inside the snapshot, from its position key."""
    return hashlib.sha256(key).hexdigest()[:24]


# Roots ----------------------------------------------------------------------------


@dataclass
class Roots:
    """The directories that the framework gave the component, by the name that a
    snapshot records, and whether a path elsewhere may be recorded as it is."""

    roots: dict[str, Path] = field(default_factory=dict)
    reserved: frozenset[str] = frozenset()
    """Real paths that the SDK leaves out when it reads or empties a directory."""
    absolute: bool = False
    """Whether a path outside every root is kept as an absolute path. Host roots move
    from one attempt to the next, so only a container whose paths are stable may say
    so."""
    mounts: frozenset[str] = frozenset()
    """The real paths of the component's data mounts. A restore empties a directory
    at or below one before it writes a `DirectoryState` there, and overwrites a file
    there, because a mount holds its fresh initial content."""
    directories: frozenset[str] = frozenset()
    """The real paths of the component's snapshot directories, which the framework keeps
    from outside."""

    bound: frozenset[str] = frozenset()
    """Bound host directories are never captured, cleared or restored."""

    def overlaps_bound(self, path: Path) -> bool:
        real = os.path.realpath(path)
        return any(
            real == mount
            or real.startswith(mount.rstrip(os.sep) + os.sep)
            or mount.startswith(real.rstrip(os.sep) + os.sep)
            for mount in self.bound
        )

    def in_directory(self, path: Path, *, inward: bool) -> str | None:
        """The snapshot directory that holds `path`; with `inward`, also one that lies
        below it, because a `DirectoryState` keeps what is below it."""
        real = os.path.realpath(path)
        for directory in sorted(self.directories):
            if real == directory or real.startswith(directory.rstrip(os.sep) + os.sep):
                return directory
            if inward and directory.startswith(real.rstrip(os.sep) + os.sep):
                return directory
        return None

    def at_mount(self, path: Path) -> bool:
        real = os.path.realpath(path)
        return any(
            real == mount or real.startswith(mount.rstrip(os.sep) + os.sep)
            for mount in self.mounts
        )

    def locate(self, path: Path, what: str) -> tuple[str, str]:
        """The root name and the path below it (``/``-separated) for `path`."""
        if self.overlaps_bound(path):
            raise AuthorError(
                f"{what} {path} overlaps a bound data directory; file state cannot capture or restore bound data"
            )
        lexical = os.path.normpath(path)
        real = os.path.realpath(path)
        for directory in sorted(self.directories):
            if real == directory or real.startswith(directory.rstrip(os.sep) + os.sep):
                raise AuthorError(
                    f"{what} {path} lies inside the snapshot directory {directory}, "
                    "which the framework captures and restores itself; remove the "
                    "state value, or take the directory out of snapshot_directories"
                )
        for name, root in sorted(self.roots.items()):
            for base in {os.path.normpath(root), os.path.realpath(root)}:
                if lexical == base or lexical.startswith(base.rstrip(os.sep) + os.sep):
                    below = os.path.relpath(lexical, base)
                    below = "" if below == "." else below
                    expected = os.path.join(os.path.realpath(root), below)
                    if os.path.normpath(expected) != real:
                        raise AuthorError(
                            f"{what} {path} reaches {real} through a symbolic link, "
                            "which a snapshot does not follow; use the real path"
                        )
                    return name, _capture_path(below.replace(os.sep, "/"))
        if self.absolute:
            _capture_path(lexical.lstrip("/"))
            return "", lexical
        if self.at_mount(path):
            raise AuthorError(
                f"{what} {path} is on an absolute data mount. File state cannot "
                "restore this mount. To keep changes, copy the data into a snapshot "
                "directory and copy it back on restore"
            )
        raise AuthorError(
            f"{what} {path} is not inside a directory that the framework gave the "
            "component (ctx.scratch or a ctx.workspace directory). A restore can only "
            "rebuild what lies in those, because the host's own directories change "
            "from one attempt to the next; put the file there"
        )

    def resolve(self, root: str, below: str) -> tuple[Path, list[str]]:
        """The root directory and the path parts of a recorded location.

        Raises:
            ValueError: The location is not one that this host accepts.
        """
        if root == "":
            if not self.absolute:
                raise ValueError(
                    f"{below!r} is recorded as an absolute path, and this host only "
                    "restores paths below the directories that the framework gives "
                    "the component"
                )
            parts = split_path(below.lstrip("/"))
            base = Path("/")
        else:
            parts = split_path(below)
            base = self.roots.get(root)
        if base is None:
            raise ValueError(
                f"the snapshot places files below {root!r}, which this attempt "
                "does not have"
            )
        target = base.joinpath(*parts)
        if self.overlaps_bound(target):
            raise ValueError("file state overlaps a bound data directory")
        if directory := self.in_directory(target, inward=True):
            raise ValueError(f"file state overlaps the snapshot directory {directory}")
        if any(
            Path(os.path.realpath(target)).is_relative_to(path)
            for path in self.reserved
        ):
            raise ValueError("file state overlaps the SDK's private directory")
        return base, parts


def _capture_path(below: str) -> str:
    """Refuse any recorded path that the restore reader would reject."""
    try:
        split_path(below)
    except ValueError as error:
        raise AuthorError(str(error)) from None
    return below


def split_path(below: str) -> list[str]:
    """The parts of a recorded relative path; a part that could leave the root, or
    could not be a file name, is refused."""
    if below == "":
        return []
    parts = below.split("/")
    for part in parts:
        if (
            part in ("", ".", "..")
            or "\0" in part
            or "\\" in part
            or len(part.encode("utf-8")) > MAX_NAME_BYTES
        ):
            raise ValueError(f"{below!r} is not a safe relative path")
    return parts


# Scanning the component's files --------------------------------------------------


def scan_file(path: Path, what: str, credentials: Sequence[bytes] = ()) -> Payload:
    """The payload of one regular file (read in a stream, hashed, not copied)."""
    try:
        status = os.lstat(path)
    except OSError:
        status = None  # reported by the read below
    if status is not None and not stat.S_ISREG(status.st_mode):
        raise AuthorError(
            f"{what} {path} is a {kind_name(status.st_mode)}, not a regular file; a "
            "FileState keeps one regular file (keep links and FIFOs inside a "
            "DirectoryState)"
        )
    too_large = status is not None and status.st_size > MAX_OBJECT_BYTES
    if too_large:
        raise AuthorError(
            f"{what} {path} is larger than the largest object, {MAX_OBJECT_BYTES} "
            "bytes (512 GiB); split it into several files"
        )
    try:
        digest, size, signature, executable = hash_file(str(path), credentials)
    except CredentialInFile:
        raise AuthorError(
            Redactor(
                value.decode("utf-8", errors="replace") for value in credentials
            ).text(
                f"{what} {path} holds a granted credential, and credentials are never persisted: "
                "keep the credential out of files that a snapshot keeps (read it with "
                "ctx.insecure_credential() when needed)"
            )
        ) from None
    except FileChanged:
        raise AuthorError(
            f"{what} {path} changed while it was read for a snapshot; a file may "
            "only change while the component runs"
        ) from None
    except OSError as error:
        raise AuthorError(
            f"{what} {path} cannot be read as a regular file ({error}); a snapshot "
            "keeps regular files and directories only, no links and no special files"
        ) from None
    return Payload(
        size=size,
        media_type=OBJECT_MEDIA_TYPE,
        digest=digest,
        path=str(path),
        signature=signature,
        executable=executable,
    )


MAX_LINK_HOPS = 40
"""The links one resolution follows at most, as Linux does (`ELOOP`); a longer chain is
refused as if it left the directory."""

_SPECIAL = (
    (stat.S_ISSOCK, "socket"),
    (stat.S_ISCHR, "character device"),
    (stat.S_ISBLK, "block device"),
)


def kind_name(mode: int) -> str:
    """What a file of `mode` is, for messages."""
    if stat.S_ISLNK(mode):
        return "symbolic link"
    if stat.S_ISFIFO(mode):
        return "FIFO"
    if stat.S_ISDIR(mode):
        return "directory"
    for test, name in _SPECIAL:
        if test(mode):
            return name
    return "special file"


@dataclass
class TreeItem:
    below: str
    payload: Payload | None
    """The content of a regular file; None for the other kinds."""
    kind: str = "file"
    """`directory`, `file`, `link` or `fifo`."""
    target: str | None = None
    """A link's text, never followed."""
    mode: int | None = None
    """A FIFO's permission bits."""


class _Outside(ValueError):
    pass


def link_problem(links: dict[str, str], below: str) -> str | None:
    """Why the link at `below` (a path in a directory tree, `/`-separated) resolves
    outside the tree, or None. `links` holds every link of the tree with its text.

    The no-sandbox rule: the target is resolved step by step from the link's directory,
    as the kernel would, following the tree's other links (chains); an absolute target,
    a `..` above the tree's root, or a chain longer than `MAX_LINK_HOPS` counts as
    outside. A target that does not exist stays inside."""
    hops = [0]

    def resolve(parts: list[str], text: str) -> list[str]:
        if text.startswith("/"):
            raise _Outside(f"its target {text!r} is an absolute path")
        current = list(parts)
        for name in text.split("/"):
            if name in ("", "."):
                continue
            if name == "..":
                if not current:
                    raise _Outside(f"{text!r} climbs above the directory")
                current.pop()
                continue
            current.append(name)
            through = links.get("/".join(current))
            if through is not None:
                hops[0] += 1
                if hops[0] > MAX_LINK_HOPS:
                    raise _Outside(
                        f"it is a chain of more than {MAX_LINK_HOPS} links (a loop?)"
                    )
                current = resolve(current[:-1], through)
        return current

    try:
        resolve(below.split("/")[:-1], links[below])
    except _Outside as outside:
        return str(outside)
    return None


NO_SANDBOX_RULE = (
    "without a sandbox, a snapshot keeps only links that stay inside the captured "
    "directory (the no-sandbox rule), so that a restored link cannot redirect the "
    "component's writes"
)


def scan_directory(
    path: Path, reserved: frozenset[str], credentials: Sequence[bytes] = ()
) -> list[TreeItem]:
    """The directories, files, links and FIFOs below `path`, in name order. A link is
    kept as its text and never followed; one that resolves outside `path` is refused
    (the no-sandbox rule), and so are sockets and devices. `reserved` real paths are
    left out."""
    try:
        status = os.lstat(path)
    except OSError as error:
        raise AuthorError(f"DirectoryState {path} cannot be read ({error})") from None
    if not stat.S_ISDIR(status.st_mode):
        raise AuthorError(
            f"DirectoryState {path} is not a directory (a link does not count)"
        )
    items: list[TreeItem] = []

    def walk(directory: str, parts: list[str]) -> None:
        try:
            with os.scandir(directory) as scanning:
                children = sorted(scanning, key=lambda child: child.name)
        except OSError as error:
            raise AuthorError(f"{directory} cannot be read ({error})") from None
        for child in children:
            below = "/".join([*parts, child.name])
            try:
                child.name.encode("utf-8")
            except UnicodeEncodeError:
                raise AuthorError(
                    f"{child.path} has a name that is not valid text; a snapshot keeps "
                    "names as text"
                ) from None
            try:
                _capture_path(below)
                mode = child.stat(follow_symlinks=False).st_mode
            except OSError as error:
                raise AuthorError(f"{child.path} cannot be read ({error})") from None
            if stat.S_ISLNK(mode):
                try:
                    target = os.readlink(child.path)
                    target.encode("utf-8")
                except UnicodeEncodeError:
                    raise AuthorError(
                        f"{child.path} is a symbolic link whose target is not valid "
                        "text; a snapshot keeps link targets as text"
                    ) from None
                except OSError as error:
                    raise AuthorError(
                        f"{child.path} cannot be read ({error})"
                    ) from None
                items.append(TreeItem(below, None, "link", target=target))
            elif stat.S_ISDIR(mode):
                if os.path.realpath(child.path) in reserved:
                    continue
                items.append(TreeItem(below, None, "directory"))
                walk(child.path, [*parts, child.name])
            elif stat.S_ISREG(mode):
                items.append(
                    TreeItem(
                        below, scan_file(Path(child.path), "the file", credentials)
                    )
                )
            elif stat.S_ISFIFO(mode):
                items.append(
                    TreeItem(below, None, "fifo", mode=stat.S_IMODE(mode) & 0o777)
                )
            else:
                raise AuthorError(
                    f"{child.path} is a {kind_name(mode)}; a DirectoryState keeps "
                    "regular files, directories, symbolic links and FIFOs, and refuses "
                    "sockets and devices: move it out of the directory"
                )

    walk(str(path), [])
    links = {item.below: item.target for item in items if item.target is not None}
    for below in links:
        problem = link_problem(links, below)
        if problem is not None:
            raise AuthorError(
                f"{os.path.join(path, below)} is a symbolic link that resolves "
                f"outside the DirectoryState {path}: {problem}. {NO_SANDBOX_RULE[0].upper()}"
                f"{NO_SANDBOX_RULE[1:]}; point it inside the directory, or replace it "
                "by what it names"
            )
    return items


# Placing payloads ----------------------------------------------------------------


class GroupMemo(dict[str, tuple[str, wire.ObjectReference]]):
    """The group entries of the last capture by name: ``(content digest, reference)``,
    and the number of groups that capture used."""

    count: int = 0


def group_count(total: int, previous: int = 0) -> int:
    """The number of groups for small payloads of `total` bytes together: a power of
    two, about `GROUP_BYTES` each, at most `MAX_GROUPS`.

    The count of the last capture (`previous`) is kept while the total stays within a
    factor of two of the range that count is meant for, so that a total moving back
    and forth across a boundary does not regroup (and recompress) every payload at
    each capture.
    """
    count = 1
    while count < MAX_GROUPS and count * GROUP_BYTES < total:
        count *= 2
    if previous and count != previous:
        capacity = previous * GROUP_BYTES
        if capacity // 4 < total <= capacity * 2:
            return previous
    return count


class Placer:
    """Gives each payload of a capture its entry, creating the entries."""

    def __init__(self, backend: HostObjects, memo: GroupMemo) -> None:
        self.backend = backend
        self.memo = memo
        self.kept: GroupMemo = GroupMemo()

    def place(self, payloads: Sequence[Payload]) -> dict[str, wire.SnapshotEntry]:
        """Assign `entry` and `member` to every payload; return the new entries."""
        entries: dict[str, wire.SnapshotEntry] = {}
        names = {payload.key: member_id(payload.key) for payload in payloads}
        if len(names) != len(payloads) or len(set(names.values())) != len(payloads):
            raise AuthorError("duplicate payload position or name in the snapshot")
        ordered = sorted(payloads, key=lambda p: (-p.size, p.key))
        standalone = [p for p in ordered[:STANDALONE_MAX] if p.size >= STANDALONE_BYTES]
        alone = {id(p) for p in standalone}
        grouped = [p for p in payloads if id(p) not in alone]
        for payload in standalone:
            name = "blob/" + names[payload.key]
            payload.entry, payload.member = name, None
            entries[name] = wire.SnapshotEntryBinary(object=self._alone(payload))
        total = sum(p.size for p in grouped)
        count = group_count(total, self.memo.count)
        self.kept.count = count
        buckets: dict[int, list[Payload]] = {}
        for payload in grouped:
            number = zlib.crc32(payload.key) % count
            payload.entry = f"blobs/{number:03d}"
            payload.member = names[payload.key]
            buckets.setdefault(number, []).append(payload)
        for number, members in sorted(buckets.items()):
            name = f"blobs/{number:03d}"
            entries[name] = wire.SnapshotEntryBinary(object=self._group(name, members))
        self.memo = self.kept
        self.kept = GroupMemo()
        return entries

    def _alone(self, payload: Payload) -> wire.ObjectReference:
        assert payload.digest is not None
        if self.backend.holds(payload.digest):
            return wire.ObjectReference(
                digest=payload.digest, media_type=payload.media_type, size=payload.size
            )
        try:
            if payload.data is not None:
                reference = self.backend.add(
                    payload.data, payload.media_type, payload.digest
                )
            else:
                assert payload.path is not None and payload.signature is not None
                reference = self.backend.add_path(
                    payload.path,
                    payload.media_type,
                    (payload.digest, payload.size, payload.signature),
                )
        except FileChanged as error:
            raise AuthorError(
                f"{error.path} changed while it was read for a snapshot"
            ) from None
        if reference.digest != payload.digest:
            raise AuthorError(
                f"{payload.path or 'an object'} changed while it was read for a snapshot"
            )
        return reference

    def _group(self, name: str, members: list[Payload]) -> wire.ObjectReference:
        members = sorted(members, key=lambda p: p.member or "")
        content = hashlib.sha256()
        for payload in members:
            content.update(
                f"{payload.member}\0{payload.size}\0{int(payload.executable)}\0"
                f"{payload.digest}\n".encode()
            )
        fingerprint = content.hexdigest()
        remembered = self.memo.get(name)
        if (
            remembered is not None
            and remembered[0] == fingerprint
            and self.backend.holds(remembered[1].digest)
        ):
            self.kept[name] = remembered
            return remembered[1]
        sink = self.backend.sink()
        try:
            writer = gzip.GzipFile(fileobj=sink, mode="wb", mtime=0, compresslevel=6)  # type: ignore[arg-type]
            with tarfile.open(
                fileobj=writer,  # type: ignore[arg-type]
                mode="w",
                format=tarfile.PAX_FORMAT,
            ) as archive:
                for payload in members:
                    info = tarfile.TarInfo(payload.member or "")
                    info.size = payload.size
                    info.mode = 0o755 if payload.executable else 0o644
                    info.mtime = 0
                    _add_member(archive, info, payload)
            writer.close()
            reference = sink.finish(GROUP_MEDIA_TYPE)
        except BaseException:
            sink.abort()
            raise
        self.kept[name] = (fingerprint, reference)
        return reference


class _Checked:
    """A file object for `tarfile` that hashes what it reads and checks that the
    file is the one that was scanned."""

    def __init__(self, path: str, payload: Payload) -> None:
        self._descriptor, self._before = open_regular(path)
        self._path = path
        self._payload = payload
        self._hasher = hashlib.sha256()
        self._read = 0

    def read(self, size: int = -1) -> bytes:
        data = os.read(self._descriptor, size if size > 0 else 1 << 20)
        self._hasher.update(data)
        self._read += len(data)
        return data

    def close(self) -> None:
        try:
            after = os.fstat(self._descriptor)
        finally:
            os.close(self._descriptor)
        if (
            signature_of(after) != signature_of(self._before)
            or "sha256:" + self._hasher.hexdigest() != self._payload.digest
            or self._read != self._payload.size
        ):
            raise AuthorError(f"{self._path} changed while it was read for a snapshot")


def _add_member(
    archive: tarfile.TarFile, info: tarfile.TarInfo, payload: Payload
) -> None:
    if payload.data is not None:
        archive.addfile(info, io.BytesIO(payload.data))
        return
    assert payload.path is not None
    try:
        source = _Checked(payload.path, payload)
    except OSError as error:
        raise AuthorError(f"{payload.path} cannot be read ({error})") from None
    try:
        archive.addfile(info, source)  # type: ignore[arg-type]
    except OSError as error:
        raise AuthorError(f"{payload.path} cannot be read ({error})") from None
    finally:
        source.close()


# Reading the layout back ---------------------------------------------------------


class _Ranged:
    """Sequential file object over an object reader, for streaming tar access."""

    def __init__(self, reader: ObjectReader, size: int) -> None:
        self._reader = reader
        self._size = size
        self._offset = 0

    def read(self, size: int = -1) -> bytes:
        want = (1 << 20) if size is None or size < 0 else size
        data = self._reader.read(self._offset, min(want, self._size - self._offset))
        self._offset += len(data)
        return data


def read_object(backend: HostObjects, reference: wire.ObjectReference) -> bytes:
    """The whole bytes of an object that the host holds."""
    reader = backend.open(reference)
    if reader is None:
        raise ValueError(f"object {reference.digest} is not held by the host")
    try:
        return reader.read(0, reference.size)
    finally:
        reader.close()


def _group_members(
    backend: HostObjects, reference: wire.ObjectReference
) -> Iterator[tuple[tarfile.TarInfo, tarfile.TarFile]]:
    """The members of a group entry in order, streamed: each is read (if at all) from
    the run export before the next is yielded."""
    reader = backend.open(reference)
    if reader is None:
        raise ValueError(f"object {reference.digest} is not held by the host")
    seen: set[str] = set()
    try:
        with tarfile.open(
            fileobj=cast(Any, _Ranged(reader, reference.size)),
            mode="r|gz",
        ) as archive:
            for info in archive:
                if not info.isreg():
                    raise ValueError(f"the group holds {info.name!r}, which is no file")
                if info.name in seen:
                    raise ValueError(f"the group member {info.name!r} is malformed")
                seen.add(info.name)
                yield info, archive
    except (tarfile.TarError, OSError, EOFError, zlib.error) as error:
        raise ValueError(f"a group entry is unreadable: {error}") from None
    finally:
        reader.close()


def _member_chunks(
    archive: tarfile.TarFile, info: tarfile.TarInfo, size: int
) -> Iterator[bytes]:
    """The bytes of a group member in chunks. The member's size is compared with the
    recorded one before anything is read, so a forged group cannot make a restore
    allocate more than the record says."""
    if info.size != size:
        raise ValueError(
            f"the group member {info.name!r} has another size than recorded"
        )
    handle = archive.extractfile(info)
    assert handle is not None
    left = size
    while left:
        chunk = handle.read(min(1 << 20, left))
        if not chunk:
            raise ValueError(f"the group member {info.name!r} is malformed")
        left -= len(chunk)
        yield chunk


def read_group(
    backend: HostObjects, reference: wire.ObjectReference, wanted: dict[str, int]
) -> dict[str, bytes]:
    """The members `wanted` (name and recorded size) of a group entry, by name; the
    other members are skipped, not read."""
    members: dict[str, bytes] = {}
    for info, archive in _group_members(backend, reference):
        size = wanted.get(info.name)
        if size is not None:
            members[info.name] = b"".join(_member_chunks(archive, info, size))
    return members


_MEMORY_KINDS = frozenset({"bytes", "bytearray", "object"})


@dataclass
class _Target:
    """A file that a restore writes: the directory below its root and its name."""

    base: Path
    parts: list[str]
    name: str
    executable: bool
    size: int


class Snapshot:
    """The entries of a snapshot being restored, with access to their payloads.

    Payloads in memory (`bytes`, `bytearray`, `sdk.Object`) are read from their group
    when the first of them is needed, only the members that the records name for
    values in memory (`expect`). The files of `sdk.FileState` and `sdk.DirectoryState`
    are written by `write_back`, streamed: each group is decompressed once and each of
    its members written straight to its file, so memory never holds file content.
    """

    def __init__(
        self,
        entries: dict[str, wire.SnapshotEntry],
        backend: HostObjects,
        roots: Roots,
        types: StateTypes,
    ) -> None:
        self.types = types
        self.entries = entries
        self.backend = backend
        self.roots = roots
        self._groups: dict[str, dict[str, bytes]] = {}
        self._claimed: set[tuple[str, str | None]] = set()
        self._wanted: dict[str, dict[str, int]] = {}
        """The members of each group that values in memory need, with their sizes."""
        self.pending: list[dict[str, Any]] = []
        """The file and directory records to write back before `restore()`."""

    def _reference(self, name: str) -> wire.ObjectReference:
        entry = self.entries.get(name)
        if not isinstance(entry, wire.SnapshotEntryBinary):
            raise ValueError(f"the entry {name!r} is absent or not a binary entry")
        return entry.object

    def expect(self, records: Iterable[dict[str, Any]]) -> None:
        """Claim every location before decoding, including directory files.
        Only in-memory payloads need to be prefetched from a group."""
        for record in records:
            kind = record.get("kind")
            if kind == "directory":
                for item in record["tree"]:
                    if item["kind"] == "file":
                        self._claim(item)
            elif kind == "file" or kind in _MEMORY_KINDS:
                self._claim(record)

    def _claim(self, record: dict[str, Any]) -> None:
        name, member = record.get("entry"), record.get("member")
        if not isinstance(name, str) or (
            member is not None and not isinstance(member, str)
        ):
            raise ValueError("invalid payload entry or member")
        if (name, member) in self._claimed:
            raise ValueError(
                f"duplicate payload reference to {name!r}, member {member!r}"
            )
        self._claimed.add((name, member))
        if record["kind"] in _MEMORY_KINDS and member is not None:
            self._wanted.setdefault(name, {})[member] = record["size"]

    def blob(self, record: dict[str, Any]) -> bytes:
        name, member, size = (
            record.get("entry"),
            record.get("member"),
            record.get("size"),
        )
        if not isinstance(name, str):
            raise ValueError("a record names no entry")
        if type(size) is not int:
            raise ValueError("a record has no size")
        reference = self._reference(name)
        if member is None:
            if reference.size != size:
                raise ValueError(
                    f"the payload in {name!r} has another size than recorded"
                )
            return read_object(self.backend, reference)
        member = str(member)
        held = self._groups.get(name, {})
        if member not in held:
            wanted = dict(self._wanted.get(name, {}))
            wanted[member] = size
            held.update(read_group(self.backend, reference, wanted))
            self._groups[name] = held
        data = held.pop(member, None)
        if data is None:
            raise ValueError(f"the entry {name!r} lacks the member {member!r}")
        if len(data) != size:
            raise ValueError(f"the payload in {name!r} has another size than recorded")
        return data

    def reference(self, record: dict[str, Any]) -> Path:
        root, below = record.get("root"), record.get("path")
        if not isinstance(root, str) or not isinstance(below, str):
            raise ValueError("a file record names no location")
        base, parts = self.roots.resolve(root, below)
        self.pending.append(record)
        return base.joinpath(*parts)

    # Writing back -------------------------------------------------------------------

    def write_back(self) -> None:
        """Write the files and folders of the records into the component's directories.

        Directories and the files that are entries of their own are written first;
        then each group is read once and its members are written to their files.

        Raises:
            ValueError: The snapshot cannot be written back (the text says why).
        """
        self._groups.clear()
        targets: dict[Path, tuple[Path, list[str], dict[str, Any]]] = {}
        for record in self.pending:
            base, parts = self.roots.resolve(record["root"], record["path"])
            target = base.resolve().joinpath(*parts)
            if target in targets:
                raise ValueError(f"two records name {target}")
            targets[target] = base, parts, record
        for target in targets:
            if any(parent in targets for parent in target.parents):
                raise ValueError(f"file records overlap at {target}")

        # Materialize all trees on their destination filesystems. Even a bad
        # member at the end of the last group must leave fresh mounts alone.
        with ExitStack() as stack:
            staged: dict[Path, Path] = {}
            grouped: dict[str, dict[str, _Target]] = {}
            for target, (base, parts, record) in targets.items():
                folder = record["kind"] == "directory"
                if not folder and not parts:
                    raise ValueError("a FileState cannot be the directory itself")
                parent = base.resolve()
                for part in parts if folder else parts[:-1]:
                    child = parent / part
                    if child.is_symlink():
                        raise ValueError(f"{child} is a link")
                    if not child.exists():
                        break
                    if not child.is_dir():
                        raise ValueError(f"{child} is not a directory")
                    parent = child
                mounted = self.roots.at_mount(target)
                if folder and target.exists():
                    if not mounted and any(
                        str(item) not in self.roots.reserved
                        for item in target.iterdir()
                    ):
                        raise ValueError(f"the directory {target} is not empty")
                elif target.is_symlink() or (
                    target.exists() and (not mounted or not target.is_file())
                ):
                    raise ValueError(f"cannot replace {target}")
                stage = Path(
                    stack.enter_context(tempfile.TemporaryDirectory(dir=parent))
                )
                staged[target] = stage / "value"
                if folder:
                    self._write_directory(stage, ["value"], record, grouped, target)
                else:
                    self._place_file(stage, ["value"], record, grouped)
            self._write_groups(grouped)

            for target, value in staged.items():
                base, parts, record = targets[target]
                folder = record["kind"] == "directory"
                destination = _open_directory(
                    base, parts if folder else parts[:-1], create=True
                )
                try:
                    if folder:
                        if self.roots.at_mount(target):
                            _clear(destination, value.parent, self.roots.reserved)
                        for item in value.iterdir():
                            os.rename(item, item.name, dst_dir_fd=destination)
                    else:
                        if self.roots.at_mount(target):
                            os.replace(value, parts[-1], dst_dir_fd=destination)
                        else:
                            os.link(value, parts[-1], dst_dir_fd=destination)
                finally:
                    os.close(destination)

    def _write_groups(self, grouped: dict[str, dict[str, _Target]]) -> None:
        for name, targets in sorted(grouped.items()):
            for info, archive in _group_members(self.backend, self._reference(name)):
                target = targets.pop(info.name, None)
                if target is None:
                    continue
                directory = _open_directory(target.base, target.parts, create=True)
                try:
                    _write_one(
                        directory,
                        target.name,
                        target.executable,
                        _member_chunks(archive, info, target.size),
                    )
                finally:
                    os.close(directory)
            if targets:
                raise ValueError(
                    f"the entry {name!r} lacks the member {min(targets)!r}"
                )

    def _place_file(
        self,
        base: Path,
        parts: list[str],
        record: dict[str, Any],
        grouped: dict[str, dict[str, _Target]],
    ) -> None:
        """Write a file that is an entry of its own now; note a group member."""
        name, member, size = (
            record.get("entry"),
            record.get("member"),
            record.get("size"),
        )
        if not isinstance(name, str) or type(size) is not int:
            raise ValueError("a file record names no entry")
        executable = record.get("exec")
        if not isinstance(executable, bool):
            raise ValueError("a file record needs a boolean exec member")
        if member is not None:
            members = grouped.setdefault(name, {})
            if str(member) in members:
                raise ValueError(f"two files name the member {member!r} of {name!r}")
            members[str(member)] = _Target(
                base, parts[:-1], parts[-1], executable, size
            )
            return
        directory = _open_directory(base, parts[:-1], create=True)
        try:
            _write_one(directory, parts[-1], executable, self._chunks(name, size))
        finally:
            os.close(directory)

    def _chunks(self, name: str, size: int) -> Iterator[bytes]:
        reference = self._reference(name)
        if reference.size != size:
            raise ValueError(f"the payload in {name!r} has another size than recorded")
        reader = self.backend.open(reference)
        if reader is None:
            raise ValueError(f"object {reference.digest} is not held by the host")
        try:
            offset = 0
            while offset < reference.size:
                chunk = reader.read(offset, min(1 << 20, reference.size - offset))
                if not chunk:
                    raise ValueError(f"object {reference.digest} ended early")
                offset += len(chunk)
                yield chunk
        finally:
            reader.close()

    def _write_directory(
        self,
        base: Path,
        parts: list[str],
        record: dict[str, Any],
        grouped: dict[str, dict[str, _Target]],
        final: Path,
    ) -> None:
        tree = record.get("tree")
        if not isinstance(tree, list):
            raise ValueError("a directory record has no tree")
        links: dict[str, str] = {}
        nodes: set[str] = set()
        for item in tree:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise ValueError("a directory tree item has no path")
            path = item["path"]
            if path in nodes:
                raise ValueError(f"duplicate directory tree item {path!r}")
            nodes.add(path)
            if any(
                final.joinpath(*split_path(path)).is_relative_to(root)
                for root in self.roots.reserved
            ):
                raise ValueError("a directory tree enters the SDK's private directory")
            if item.get("kind") == "link":
                text = item.get("target")
                if not isinstance(text, str) or not text or "\0" in text:
                    raise ValueError(f"the link {item.get('path')!r} has no target")
                links[str(item.get("path"))] = text
        for below, text in sorted(links.items()):
            problem = link_problem(links, below)
            if problem is not None:
                raise ValueError(
                    f"the link {below!r} -> {text!r} of the directory "
                    f"{final} resolves outside it: {problem}; " + NO_SANDBOX_RULE
                )
        target = _open_directory(base, parts, create=True)
        try:
            for item in tree:
                below = split_path(str(item["path"]))
                if not below:
                    raise ValueError("a directory tree names its own root")
                if item["kind"] == "directory":
                    os.close(_open_directory(target, below, create=True, fd=True))
                elif item["kind"] == "file":
                    os.close(_open_directory(target, below[:-1], create=True, fd=True))
                    self._place_file(base, [*parts, *below], item, grouped)
                elif item["kind"] in ("link", "fifo"):
                    _write_node(target, below, item)
                else:
                    raise ValueError(
                        f"a directory tree item has the kind {item['kind']!r}"
                    )
        finally:
            os.close(target)


def _write_node(target: int, below: list[str], item: dict[str, Any]) -> None:
    """Create a link (its text, never followed) or a FIFO (with its mode) below the
    directory descriptor `target`."""
    directory = _open_directory(target, below[:-1], create=True, fd=True)
    try:
        name = below[-1]
        if item["kind"] == "link":
            try:
                os.symlink(str(item["target"]), name, dir_fd=directory)
            except OSError as error:
                raise ValueError(
                    f"the link {name!r} cannot be created ({error})"
                ) from None
            return
        mode = item.get("mode")
        if type(mode) is not int or not 0 <= mode <= 0o777:
            raise ValueError(f"the FIFO {name!r} has no mode")
        try:
            os.mkfifo(name, mode, dir_fd=directory)
            # mkfifo applies the umask; the node was just made, in a directory reached
            # without following a link.
            os.chmod(name, mode, dir_fd=directory)
        except OSError as error:
            raise ValueError(f"the FIFO {name!r} cannot be created ({error})") from None
    finally:
        os.close(directory)


def _clear(directory: int, stage: Path, reserved: frozenset[str]) -> None:
    """Remove fresh mount contents, keeping the staging and SDK directories."""
    keep = [stage.stat(), *(os.stat(path) for path in reserved)]
    for name in os.listdir(directory):
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if any(os.path.samestat(info, held) for held in keep):
            continue
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(name, dir_fd=directory)
        else:
            os.unlink(name, dir_fd=directory)


def _open_directory(
    base: Path | int, parts: Sequence[str], *, create: bool, fd: bool = False
) -> int:
    """A descriptor for `parts` below `base`, made without following a link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    try:
        if fd:
            current = os.dup(cast(int, base))
        else:
            current = os.open(cast(Path, base), flags)
    except OSError as error:
        raise ValueError(f"the directory {base} cannot be opened ({error})") from None
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, 0o777, dir_fd=current)
                except FileExistsError:
                    pass
            try:
                following = os.open(part, flags | os.O_NOFOLLOW, dir_fd=current)
            except OSError as error:
                raise ValueError(
                    f"{part!r} cannot be entered without following a link ({error})"
                ) from None
            os.close(current)
            current = following
    except BaseException:
        os.close(current)
        raise
    return current


def _write_one(
    directory: int, name: str, executable: bool, chunks: Iterator[bytes]
) -> None:
    try:
        descriptor = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o777 if executable else 0o666,
            dir_fd=directory,
        )
    except OSError as error:
        raise ValueError(f"{name!r} cannot be created ({error})") from None
    try:
        size = 0
        for chunk in chunks:
            size += len(chunk)
            if is_zero(chunk):
                # A run of zeros is left as a hole: a sparse file stays sparse.
                os.lseek(descriptor, len(chunk), os.SEEK_CUR)
                continue
            view = memoryview(chunk)
            while view:
                view = view[os.write(descriptor, view) :]
        os.ftruncate(descriptor, size)
        if executable:
            os.fchmod(descriptor, os.fstat(descriptor).st_mode | stat.S_IXUSR)
    finally:
        os.close(descriptor)


def tree_documents(
    items: Sequence[TreeItem],
) -> list[dict[str, Any]]:
    """The tree of a directory record, from scanned items that are placed."""
    result: list[dict[str, Any]] = []
    for item in items:
        if item.kind == "link":
            result.append({"path": item.below, "kind": "link", "target": item.target})
        elif item.kind == "fifo":
            result.append({"path": item.below, "kind": "fifo", "mode": item.mode})
        elif item.payload is None:
            result.append({"path": item.below, "kind": "directory"})
        else:
            result.append(
                {
                    "path": item.below,
                    "kind": "file",
                    "exec": item.payload.executable,
                    "size": item.payload.size,
                    "entry": item.payload.entry,
                    "member": item.payload.member,
                }
            )
    return result
