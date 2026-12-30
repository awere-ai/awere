"""Reuse a full verification of an installed data tree when its metadata agrees."""

from __future__ import annotations

import grp
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from awere.base.canonical import canonical_bytes, parse_json_bytes
from awere.base.digest import PREFIX, is_digest
from awere.directories.sources import install_data, walk

_MIN_SIZE = 64 * 1024**2
_RECENT_NS = 2 * 10**9
_RELIABLE = frozenset({"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "tmpfs"})
VERIFICATION_TEMP_PREFIX = ".verify-stage-"


def verification_record(tree: Path) -> Path:
    return tree.with_name(".verified-" + tree.name)


def _filesystem(tree: Path) -> str | None:
    """Find the tree's filesystem in mountinfo. Nested mounts need a full check."""
    device = tree.lstat().st_dev
    expected_device = f"{os.major(device)}:{os.minor(device)}"
    best: Path | None = None
    types: set[str] = set()
    with open("/proc/self/mountinfo", "rb") as table:
        for line in table:
            before, separator, after = line.rstrip(b"\n").partition(b" - ")
            fields = before.split(b" ")
            if not separator or len(fields) < 6 or not after:
                return None
            point = Path(
                os.fsdecode(
                    re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[4])
                )
            )
            if point != tree and point.is_relative_to(tree):
                return None
            if not tree.is_relative_to(point):
                continue
            if best is None or len(point.parts) > len(best.parts):
                best = point
                types.clear()
            if point == best and fields[2].decode("ascii") == expected_device:
                types.add(after.split(b" ", 1)[0].decode("ascii"))
    return types.pop() if len(types) == 1 else None


@dataclass(frozen=True, slots=True)
class _Metadata:
    digest: str
    size: int
    latest_ns: int
    protected: bool


def _protected(info: os.stat_result) -> bool:
    return info.st_uid == os.geteuid() and not info.st_mode & (
        stat.S_IWGRP | stat.S_IWOTH
    )


class UnprotectedScratch(OSError):
    """The temporary path cannot protect a private data copy."""

    def __init__(self, path: Path) -> None:
        super().__init__(
            f"other users can change {path}, {_reason(path)}, so the temporary directory"
            " cannot keep a private copy of the data"
        )
        self.fix = "set TMPDIR to a directory you own and only you can write."
        info = path.lstat()
        if info.st_mode & stat.S_IWGRP and not stat.S_ISLNK(info.st_mode):
            try:
                group = grp.getgrgid(info.st_gid).gr_name
            except KeyError:
                group = str(info.st_gid)
            self.fix += (
                f" To remove write access for group {group}, use chmod g-w on {path}."
            )


def _unprotected_directory(path: Path) -> Path | None:
    """Return the first directory from the root that fails the check."""
    path = path.absolute()
    system = Path(path.anchor).stat().st_uid
    private = False
    pending = deque(path.parts[1:])
    parent = Path(path.anchor)
    links = 0
    while pending:
        part = pending.popleft()
        if part == "..":
            pending.extendleft(reversed(parent.parent.parts[1:]))
            private = False
            parent = Path(path.anchor)
            continue
        parent /= part
        info = parent.lstat()
        if stat.S_ISLNK(info.st_mode):
            # The containing directory has passed. Check the target hierarchy
            # too, including any further links before a .. component.
            links += 1
            if links > 40 or info.st_uid not in (0, os.geteuid(), system):
                return parent
            target = parent.readlink()
            parent = parent.parent
            if target.is_absolute():
                parent = Path(target.anchor)
                private = False
                target = target.relative_to(target.anchor)
            pending.extendleft(reversed(target.parts))
            continue
        if not pending:
            return None if stat.S_ISDIR(info.st_mode) and _protected(info) else parent
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (
            0,
            os.geteuid(),
            system,
        ):
            return parent
        # A sticky directory protects the next owned entry. Below a private
        # directory other users cannot reach the path through this hierarchy.
        if not private and info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            return parent
        private |= not bool(info.st_mode & 0o011)
    return None if _protected(parent.stat()) else parent


def _reason(path: Path) -> str:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return f"symbolic link owned by user {info.st_uid}"
    if info.st_uid not in (0, os.geteuid(), Path(path.anchor).stat().st_uid):
        return f"owned by user {info.st_uid}"
    if info.st_mode & stat.S_IWOTH:
        return (
            "world-writable"
            if info.st_mode & stat.S_ISVTX
            else "world-writable without sticky bit"
        )
    if info.st_mode & stat.S_IWGRP:
        return (
            "group-writable"
            if info.st_mode & stat.S_ISVTX
            else "group-writable without sticky bit"
        )
    return f"owned by user {info.st_uid}"


def _metadata(tree: Path) -> _Metadata | None:
    """Hash metadata only. The mode includes the kind, and links are never followed."""
    hasher = hashlib.sha256()
    size = 0
    protected = True
    latest_ns = 0
    start = os.fsencode(tree)

    def add(path: bytes, info: os.stat_result) -> None:
        nonlocal size, latest_ns, protected
        # Symlinks have no writable contents. Their directory protects them.
        if not stat.S_ISLNK(info.st_mode):
            protected &= _protected(info)
        if stat.S_ISREG(info.st_mode):
            size += info.st_size
        latest_ns = max(latest_ns, info.st_mtime_ns, info.st_ctime_ns)
        row = (
            os.fsdecode(path),
            info.st_size,
            info.st_mode,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_ino,
            info.st_dev,
        )
        hasher.update(json.dumps(row, separators=(",", ":")).encode("ascii") + b"\n")

    def onerror(error: OSError) -> None:
        raise error

    visited = False
    for path, dirs, files, fd in os.fwalk(
        start, follow_symlinks=False, onerror=onerror
    ):
        relative = os.path.relpath(path, start)
        if not visited:
            add(relative, os.fstat(fd))
            visited = True
        dirs.sort()
        for name in sorted(dirs + files):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            add(os.path.join(relative, name), info)
    if not visited:
        return None
    return _Metadata(PREFIX + hasher.hexdigest(), size, latest_ns, protected)


def _matches(path: Path, expected: str, metadata: _Metadata, now_ns: int) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not _protected(info):
                return False
            raw = stream.read(513)
        if len(raw) > 512:
            return False
        record = parse_json_bytes(raw)
    except (OSError, ValueError):
        return False
    if not isinstance(record, dict):
        return False
    checked = record.get("checked_ns")
    return (
        type(record.get("version")) is int
        and record["version"] == 1
        and record.get("tree") == expected
        and record.get("metadata") == metadata.digest
        and type(checked) is int
        and metadata.latest_ns < checked - _RECENT_NS
        and checked <= now_ns
    )


def _remember(path: Path, expected: str, metadata: _Metadata, checked_ns: int) -> None:
    raw = canonical_bytes(
        {
            "version": 1,
            "tree": expected,
            "metadata": metadata.digest,
            "checked_ns": checked_ns,
        }
    )
    with suppress(OSError):
        fd, name = tempfile.mkstemp(prefix=VERIFICATION_TEMP_PREFIX, dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)


def installed_digest(
    tree: Path,
    expected: str,
    *,
    copies: dict[Path, tempfile.TemporaryDirectory[str]] | None = None,
) -> str | None:
    """Check a pool tree by content or by a matching record of a full verification."""
    if tree.is_symlink():
        return None
    # Anchor the timestamp before either scan. A recent or future timestamp
    # could hide a change on the same filesystem clock tick.
    checked = time.time_ns()
    before = _metadata(tree) if _unprotected_directory(tree.parent) is None else None
    if before is None or not before.protected:
        if copies is None:
            return walk(tree, check_writable=False)
        # Mount the very copy we hash. Holding the parent until the attempt
        # ends also covers dynamic instances launched later.
        scratch = tempfile.TemporaryDirectory(prefix="awere-data-")
        pool = Path(scratch.name)
        unprotected = _unprotected_directory(pool)
        if unprotected is not None:
            scratch.cleanup()
            raise UnprotectedScratch(unprotected)
        actual, _, _ = install_data(pool, tree)
        copies[tree] = scratch
        return actual

    if (
        os.environ.get("AWERE_DATA_CHECK") == "full"
        or not is_digest(expected)
        or before.size <= _MIN_SIZE
        or before.latest_ns >= checked - _RECENT_NS
    ):
        return walk(tree, check_writable=False)
    try:
        filesystem = _filesystem(tree)
    except (OSError, ValueError):
        filesystem = None
    if filesystem not in _RELIABLE:
        return walk(tree, check_writable=False)

    record = verification_record(tree)
    if _matches(record, expected, before, checked):
        return expected

    actual = walk(tree, check_writable=False)
    if actual == expected:
        # A digest only vouches for metadata that stayed stable across the full
        # walk. An interrupted or racing check must never leave a usable record.
        stable = False
        with suppress(OSError, ValueError):
            stable = _filesystem(tree) == filesystem and _metadata(tree) == before
        if not stable:
            return walk(tree, check_writable=False)
        recorded = time.time_ns()
        if recorded >= checked:
            _remember(record, expected, before, recorded)
    return actual
