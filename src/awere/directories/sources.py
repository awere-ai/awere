"""An experimenter's data (S9 9.4.9): the walk of a `data_bindings` source, and the
data pool of an experiment.

A read-only bind still allows `connect` to a host socket, so at L2 every attempt walks a
`path` source before launch. A socket, FIFO or device is refused, and so is a directory
that the run's user or others can write, since a later writer could add a node. The rule
stops accidents: a same-user process that changes the modes first is outside the threat
model. A pool directory is named by the digest of the same walk, which is checked
before an attempt uses it.

The digest of a directory is the digest of one canonical document, the sorted list of
its nodes: `{path, kind: "file", digest, size, executable}`, `{path, kind: "link", target}`
and `{path, kind: "directory"}`.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

from awere.base.canonical import JsonValue
from awere.base.digest import canonical_digest, stream_digest
from awere.base.filesystem import remove_tree


@dataclass(frozen=True)
class SourceProblem:
    """Why a source cannot be mounted: a refusal code and the reason."""

    code: str
    why: str


class SourceRefused(ValueError):
    def __init__(self, problem: SourceProblem) -> None:
        super().__init__(problem.why)
        self.problem = problem


def _writable(info: os.stat_result) -> bool:
    mode = info.st_mode
    if mode & stat.S_IWOTH:
        return True
    if info.st_uid == os.geteuid():
        return bool(mode & stat.S_IWUSR)
    groups = {os.getegid(), *os.getgroups()}
    return bool(mode & stat.S_IWGRP) and info.st_gid in groups


def _hash_file(name: str, directory: int) -> tuple[str, int]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    descriptor = os.open(name, flags, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as stream:
        return stream_digest(stream)


def walk(root: Path, *, hashed: bool = True, check_writable: bool = True) -> str | None:
    """Walk a directory; its digest when `hashed`.

    Raises:
        SourceRefused: `data_mount_special_file` or `data_mount_writable`.
    """
    nodes = _walk(root, hashed=hashed, check_writable=check_writable)
    return canonical_digest(nodes) if hashed else None


def tree_nodes(root: Path) -> list[dict[str, JsonValue]]:
    """Read the nodes in the canonical data tree digest encoding."""
    return _walk(root, hashed=True, check_writable=False)


def _walk_error(error: OSError) -> None:
    raise error


def _walk(
    root: Path, *, hashed: bool, check_writable: bool
) -> list[dict[str, JsonValue]]:
    nodes: list[dict[str, JsonValue]] = []
    start = os.fsencode(root)
    for directory, dirs, files, descriptor in os.fwalk(
        start, follow_symlinks=False, onerror=_walk_error
    ):
        relative = os.path.relpath(directory, start)
        prefix = b"" if relative == b"." else relative + b"/"
        if check_writable and _writable(os.fstat(descriptor)):
            raise SourceRefused(
                SourceProblem(
                    "data_mount_writable",
                    f"the directory {os.fsdecode(directory)} can be written by the"
                    " run's user or by others",
                )
            )
        if prefix:
            nodes.append({"path": os.fsdecode(prefix[:-1]), "kind": "directory"})
        # Without following links, a link to a directory is listed in `dirs` and not
        # descended into; it is a `link` node like any other.
        linked = [
            name
            for name in dirs
            if stat.S_ISLNK(
                os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode
            )
        ]
        for name in [*linked, *files]:
            shown = os.fsdecode(prefix + name)
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                if hashed:
                    target = os.readlink(name, dir_fd=descriptor)
                    nodes.append(
                        {
                            "path": shown,
                            "kind": "link",
                            "target": os.fsdecode(target),
                        }
                    )
            elif not stat.S_ISREG(info.st_mode):
                raise SourceRefused(
                    SourceProblem(
                        "data_mount_special_file",
                        f"{os.fsdecode(directory)} holds {os.fsdecode(name)!r}, a"
                        " socket, FIFO or device",
                    )
                )
            elif hashed:
                digest, size = _hash_file(os.fsdecode(name), descriptor)
                nodes.append(
                    {
                        "path": shown,
                        "kind": "file",
                        "digest": digest,
                        "size": size,
                        "executable": bool(info.st_mode & stat.S_IXUSR),
                    }
                )
    nodes.sort(key=lambda node: str(node["path"]))
    return nodes


def pool_entry(pool: Path, digest: str) -> Path:
    return pool / ("sha256-" + digest.removeprefix("sha256:"))


@dataclass(frozen=True)
class DataPool:
    """The data pool with entries hidden by a held experiment read view."""

    directory: Path
    hidden: frozenset[str]

    def entry(self, digest: str) -> Path | None:
        path = pool_entry(self.directory, digest)
        return None if path.name in self.hidden else path


def data_entry(pool: Path | DataPool | None, digest: str) -> Path | None:
    if isinstance(pool, DataPool):
        return pool.entry(digest)
    return None if pool is None else pool_entry(pool, digest)


def _protect_copy(root: Path) -> None:
    """Keep regular files read-only and let the owner remove the copied tree."""
    for directory, _, files in os.walk(root, onerror=_walk_error):
        os.chmod(directory, (os.stat(directory).st_mode & 0o555) | stat.S_IRWXU)
        for name in files:
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                os.chmod(path, os.stat(path).st_mode & 0o555)


def _copy_file(source: str, destination: str) -> str:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    descriptor = os.open(source, flags)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise SourceRefused(
                SourceProblem(
                    "data_mount_special_file",
                    f"{source} is a socket, FIFO or device",
                )
            )
        with open(destination, "wb") as copied:
            shutil.copyfileobj(stream, copied)
    shutil.copystat(source, destination, follow_symlinks=False)
    return destination


def install_data(pool: Path, source: Path) -> tuple[str, Path, bool]:
    """Copy the directory `source` into the data pool: `(digest, entry, added)`.

    Raises:
        SourceRefused: it holds a socket, FIFO or device.
        OSError: the pool cannot be written.
    """
    walk(source, hashed=False, check_writable=False)
    pool.mkdir(parents=True, exist_ok=True)
    temporary = pool / f".tmp-{os.getpid()}-{secrets.token_hex(4)}"
    try:
        shutil.copytree(source, temporary, symlinks=True, copy_function=_copy_file)
        _protect_copy(temporary)
        digest = walk(temporary, check_writable=False)
        assert digest is not None
        target = pool_entry(pool, digest)
        if target.is_dir():
            return digest, target, False
        try:
            os.rename(temporary, target)
        except OSError:
            if not target.is_dir():
                raise
            return digest, target, False
    finally:
        # A partial copy may have inherited read-only source directories.
        with contextlib.suppress(OSError):
            remove_tree(temporary)
    return digest, target, True
