"""Failure-atomic publication of an export file."""

from __future__ import annotations

import os
import re
import stat
import tempfile
from contextlib import suppress
from pathlib import Path

from awere.base.filesystem import remove_tree
from awere.export.sealing import ErrorFactory
from awere.workspace import process_alive


def is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def export_parent(error_type: ErrorFactory, output: Path) -> Path:
    """The resolved directory an export is written into, which must exist."""
    try:
        return output.parent.resolve(strict=True)
    except OSError as error:
        raise error_type(
            f"the output directory {output.parent} cannot be used: {error.strerror}"
        ) from None


def publish_export(
    error_type: ErrorFactory, temporary: Path, output: Path, parent: Path
) -> None:
    """Publish one complete inode, rolling it back after every reported failure."""
    identity = temporary.stat()
    try:
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.link(temporary, output)
        _fsync_directory(error_type, parent)
        os.unlink(temporary)
        _fsync_directory(error_type, parent)
    except BaseException as error:
        cleanup_failures: list[BaseException] = []
        try:
            _remove_owned_destination(
                error_type, output, identity.st_dev, identity.st_ino
            )
        except BaseException as cleanup_error:
            cleanup_failures.append(cleanup_error)
        try:
            remove_temporary(error_type, temporary)
        except BaseException as cleanup_error:
            cleanup_failures.append(cleanup_error)
        try:
            _fsync_directory(error_type, parent)
        except BaseException as cleanup_error:
            cleanup_failures.append(cleanup_error)
        if cleanup_failures:
            raise error_type(
                "run export publication failed and cleanup could not be proven"
            ) from error
        raise


def _remove_owned_destination(
    error_type: ErrorFactory, output: Path, device: int, inode: int
) -> None:
    try:
        current = output.lstat()
    except FileNotFoundError:
        return
    if current.st_dev != device or current.st_ino != inode:
        raise error_type("run export destination was replaced during publication")
    _unlink_with_retry(error_type, output)


def remove_temporary(error_type: ErrorFactory, path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    _unlink_with_retry(error_type, path)


def _unlink_with_retry(error_type: ErrorFactory, path: Path) -> None:
    failure: OSError | None = None
    for _ in range(3):
        try:
            os.unlink(path)
            return
        except FileNotFoundError:
            return
        except OSError as error:
            failure = error
    assert failure is not None
    raise failure


def _fsync_directory(error_type: ErrorFactory, path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


_STAGING = re.compile(r"\.awere-(?:load|export)-([1-9][0-9]{0,9})-[a-z0-9_]{8}")

_MARKER = ".awere-staging"
_MAGIC = b"awere export and load staging v1\n"


def _owned(entry: Path) -> bool:
    """Check that the directory was created by staging before deleting it."""
    with suppress(OSError):
        descriptor = os.open(
            entry / _MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        with os.fdopen(descriptor, "rb") as stream:
            return stat.S_ISREG(os.fstat(stream.fileno()).st_mode) and (
                stream.read(len(_MAGIC) + 1) == _MAGIC
            )
    return False


def staging(parent: Path, *, loading: bool = False) -> tempfile.TemporaryDirectory[str]:
    """Reclaim staging owned by exited processes, then create this operation's."""
    with suppress(
        OSError
    ):  # creating scratch may be allowed without listing its parent
        for entry in parent.iterdir():
            match = _STAGING.fullmatch(entry.name)
            if match is None or entry.is_symlink() or not entry.is_dir():
                continue
            pid = int(match[1])
            if pid <= 2**31 - 1 and not process_alive(pid) and _owned(entry):
                with suppress(OSError):
                    remove_tree(entry)
    operation = "load" if loading else "export"
    workspace = tempfile.TemporaryDirectory(
        prefix=f".awere-{operation}-{os.getpid()}-", dir=parent
    )
    try:
        (Path(workspace.name) / _MARKER).write_bytes(_MAGIC)
    except BaseException:
        workspace.cleanup()
        raise
    return workspace
