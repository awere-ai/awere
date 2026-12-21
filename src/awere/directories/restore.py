"""The write-back of a tree (S7 7.11.1), after the fresh working directory and data
and before the host starts. A tree may come from an imported checkpoint, so it holds to the
rules of a capture: each step works on a descriptor with `O_NOFOLLOW`, a file is created
with `O_EXCL`, an outward link is refused without a sandbox, and the bits beyond the
permissions are refused with the tree (`awere.schemas.documents.tree_problem`).

The directory is made equal to the tree: what the package's data put there goes, because
the tree is the whole directory at the cut. A socket is not recreated: it is the route of
a process that is gone, and the paths of those left out are returned, to be reported.
"""

from __future__ import annotations

import contextlib
import logging
import os
import stat
from typing import cast

from awere.directories.capture import CHUNK
from awere.directories.tree import (
    RESTORE_REFUSED,
    Directory,
    DirectoryRefused,
    Node,
    Place,
    object_of,
    raw_name,
    refuse_outward_hierarchy,
)
from awere.schemas.documents import TREE_ROOT, name_display
from awere.values.storage import ObjectStore

_log = logging.getLogger("awere.directories")

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_PATH = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def _refused(path: str, what: str) -> DirectoryRefused:
    return DirectoryRefused(RESTORE_REFUSED, f"{path!r} {what}")


def _enter(name: str, parent: int, path: str, *, make: bool) -> int | None:
    """A directory below `parent`, made when `make` says so. It is never reached through
    a link. None when it does not exist and `make` is false."""
    if make:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, 0o755, dir_fd=parent)
    try:
        return os.open(name, _DIRECTORY, dir_fd=parent)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _refused(path, f"cannot be entered ({error.strerror})") from None


def _let_owner_in(held: int) -> int | None:
    """Give the owner of the directory `held` read, write and search permission, so that
    its entries can be listed and removed; return its mode before, or None when it had
    them. `held` may be an `O_PATH` descriptor, which `fchmod` does not take."""
    mode = stat.S_IMODE(os.fstat(held).st_mode)
    if mode & stat.S_IRWXU == stat.S_IRWXU:
        return None
    os.chmod(f"/proc/self/fd/{held}", mode | stat.S_IRWXU)
    return mode


def _open_to_empty(name: str, parent: int) -> int:
    """A directory below `parent`, never reached through a link, opened so that its
    entries can go, even when its mode gave its owner no permission to remove them (a
    restored read-only directory)."""
    held = os.open(name, _PATH, dir_fd=parent)
    try:
        _let_owner_in(held)
        return os.open(".", _DIRECTORY, dir_fd=held)
    finally:
        os.close(held)


def _remove(name: str, parent: int) -> None:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISDIR(info.st_mode):
        inner = _open_to_empty(name, parent)
        try:
            _empty(inner)
        finally:
            os.close(inner)
        os.rmdir(name, dir_fd=parent)
    else:
        os.unlink(name, dir_fd=parent)


def _empty(descriptor: int) -> None:
    for name in os.listdir(descriptor):
        _remove(name, descriptor)


def _write_file(name: bytes, parent: int, node: Node, objects: ObjectStore) -> None:
    mode = cast(int, node["mode"])
    descriptor = os.open(name, _NEW_FILE, 0o600, dir_fd=parent)
    try:
        # The reader checks the size and the digest when the object ends.
        with objects.open(object_of(node)) as reader:
            for chunk in reader.chunks(CHUNK):
                view = memoryview(chunk)
                while view:
                    view = view[os.write(descriptor, view) :]
        os.fchmod(descriptor, mode)
    finally:
        os.close(descriptor)


def _write_fifo(name: bytes, parent: int, mode: int) -> None:
    os.mkfifo(name, 0o600, dir_fd=parent)
    held = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        if not stat.S_ISFIFO(os.fstat(held).st_mode):
            raise _refused(os.fsdecode(name), "is not the FIFO that was made")
        # `fchmod` takes no `O_PATH` descriptor, and a mode must pass the umask.
        os.chmod(f"/proc/self/fd/{held}", mode)
    finally:
        os.close(held)


def _fill(
    descriptor: int,
    path: str,
    directory: Directory,
    objects: ObjectStore,
    skipped: list[str],
) -> None:
    for node in directory.entries:
        text = cast(str, node["name"])
        name = raw_name(text)
        match node["kind"]:
            case "directory":
                os.mkdir(name, 0o700, dir_fd=descriptor)
                inner = os.open(name, _DIRECTORY, dir_fd=descriptor)
                try:
                    child = directory.children[text]
                    child_path = text if path == TREE_ROOT else f"{path}/{text}"
                    _fill(inner, child_path, child, objects, skipped)
                    # Last: a directory without write permission can hold children.
                    os.fchmod(inner, cast(int, child.mode))
                finally:
                    os.close(inner)
            case "file":
                _write_file(name, descriptor, node, objects)
            case "link":
                os.symlink(raw_name(cast(str, node["target"])), name, dir_fd=descriptor)
            case "socket":
                skipped.append(
                    name_display(text if path == TREE_ROOT else f"{path}/{text}")
                )
            case _:
                _write_fifo(name, descriptor, cast(int, node["mode"]))


def restore_tree(
    place: Place, nodes: Directory, objects: ObjectStore, *, sandboxed: bool
) -> list[str]:
    """Make the directory at `place` equal to the checked hierarchy of `read_hierarchy`, and
    return the paths of the sockets that it leaves out, as people read them.

    Raises:
        DirectoryRefused: `directory_restore_refused`.
        ObjectIntegrityError, ObjectNotFoundError: the store cannot give a file.
        OSError: the disk refused.
    """
    refuse_outward_hierarchy(nodes, sandboxed=sandboxed, code=RESTORE_REFUSED)
    skipped: list[str] = []
    anchor = os.open(place.anchor, _DIRECTORY)
    held = [anchor]
    try:
        current = anchor
        path = ""
        for part in place.parts[:-1]:
            path = f"{path}/{part}".removeprefix("/")
            inner = _enter(part, current, path, make=bool(nodes))
            if inner is None:
                return skipped
            held.append(inner)
            current = inner
        if place.parts:
            name = place.parts[-1]
            with contextlib.suppress(FileNotFoundError):
                info = os.stat(name, dir_fd=current, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    os.unlink(name, dir_fd=current)
            if not nodes:
                with contextlib.suppress(FileNotFoundError):
                    _remove(name, current)
                return skipped
            root = _enter(name, current, name, make=True)
            assert root is not None
            held.append(root)
            current = root
        # A directory restored read-only before is emptied all the same; its mode is the
        # tree's again once it is filled.
        mode = _let_owner_in(current)
        _empty(current)
        if nodes:
            _fill(current, TREE_ROOT, nodes, objects, skipped)
            os.fchmod(current, cast(int, nodes.mode))
        elif mode is not None:
            os.fchmod(current, mode)
        if skipped:
            _log.warning(
                "a restored directory has %d socket(s) that are not recreated: %s",
                len(skipped),
                ", ".join(skipped),
            )
        return skipped
    finally:
        for descriptor in held:
            os.close(descriptor)
