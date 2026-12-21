"""The bytes of a scenario's request objects: where they are read from, and how.

In a package, a request object names its bytes by digest, and the suite reads only the
member `sha256-<hex>` of `conformance-objects.tar` beside the scenario file (a tar in the
bundle form, `awere.base.tar`): no path written by the author is ever opened. The
package digest covers the tar. In a development directory (and in a scenario file
outside a package) a request object may name its file instead, a path below the
scenario's directory; packing reads it and puts its bytes into the tar. Both open files
through `read_below`, which

* opens every component of the path without following a link (the directory that holds
  the scenario is where the walk starts; a link above it is the author's own business),
* requires a regular file with a link count of 1 (a hard link would be the same bytes
  as a file somewhere else), and
* reads at most `MAX_OBJECT_BYTES`.

A scenario holds at most `MAX_TOTAL_BYTES` of objects: the bytes are embedded in the
requester that the suite generates, and the digest of the requester covers them.
"""

from __future__ import annotations

import io
import os
import stat
from collections.abc import Sequence
from pathlib import Path

from awere.base.tar import BundleError, TarReader
from awere.package.layout import OBJECTS_FILE

MAX_OBJECT_BYTES = 8 * 2**20
"""The largest object of a scenario: one page of the object store (S7 7.3)."""
MAX_TOTAL_BYTES = 32 * 2**20
"""The most bytes of objects in one scenario."""
MAX_TAR_BYTES = MAX_TOTAL_BYTES + 8 * 2**20
"""The largest `conformance-objects.tar`: the objects and the tar's own headers."""


class UnsafeFile(Exception):
    """A file that the suite will not read, with the reason."""


def object_file(digest: str) -> str:
    """The member of `conformance-objects.tar` that holds the bytes with this digest."""
    return "sha256-" + digest.removeprefix("sha256:")


def read_below(
    base: Path, parts: Sequence[str], limit: int = MAX_OBJECT_BYTES
) -> bytes:
    """The bytes of the regular file `parts` below the directory `base`.

    Raises:
        UnsafeFile: a component is missing, is a link, or is not a directory (the file:
            not a regular file); the file has several links or is larger than `limit`.
    """
    flags = os.O_RDONLY | os.O_CLOEXEC
    try:
        fd = os.open(base, flags | os.O_DIRECTORY)
    except OSError as error:
        raise UnsafeFile(f"{base} cannot be opened: {error.strerror}") from None
    try:
        walked: list[str] = []
        for index, name in enumerate(parts):
            walked.append(name)
            shown = "/".join(walked)
            last = index == len(parts) - 1
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError as error:
                raise UnsafeFile(f"{shown} cannot be read: {error.strerror}") from None
            if stat.S_ISLNK(info.st_mode):
                raise UnsafeFile(f"{shown} is a symbolic link")
            if last and not stat.S_ISREG(info.st_mode):
                raise UnsafeFile(f"{shown} is not a regular file")
            if not last and not stat.S_ISDIR(info.st_mode):
                raise UnsafeFile(f"{shown} is not a directory")
            extra = os.O_NONBLOCK if last else os.O_DIRECTORY
            try:
                child = os.open(name, flags | os.O_NOFOLLOW | extra, dir_fd=fd)
            except OSError as error:
                raise UnsafeFile(
                    f"{shown} cannot be opened: {error.strerror}"
                ) from None
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        shown = "/".join(walked)
        if not stat.S_ISREG(info.st_mode):
            raise UnsafeFile(f"{shown} is not a regular file")
        if info.st_nlink != 1:
            raise UnsafeFile(
                f"{shown} has {info.st_nlink} links, and the suite reads only a file "
                "with one"
            )
        if info.st_size > limit:
            raise UnsafeFile(f"{shown} is larger than {limit} bytes, the limit")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise UnsafeFile(f"{shown} is larger than {limit} bytes, the limit")
        return data
    finally:
        os.close(fd)


def _objects(directory: Path) -> dict[str, bytes]:
    """The members of `conformance-objects.tar` below `directory`, by name; none when
    the tar is not there.

    Raises:
        UnsafeFile: the tar cannot be read safely, or is not in the bundle form.
    """
    if not os.path.lexists(directory / OBJECTS_FILE):
        return {}
    data = read_below(directory, [OBJECTS_FILE], MAX_TAR_BYTES)
    try:
        with TarReader(io.BytesIO(data), compressed=False) as reader:
            return {member.path: reader.read(member) for member in reader.members}
    except BundleError as error:
        raise UnsafeFile(f"{OBJECTS_FILE}: {error.why}") from None


def read_object(directory: Path, name: str, limit: int = MAX_OBJECT_BYTES) -> bytes:
    """The bytes of the member `name` of `conformance-objects.tar` below `directory`.

    Raises:
        UnsafeFile: the tar cannot be read, has no such member, or the member is
            larger than `limit`.
    """
    found = _objects(directory).get(name)
    if found is None:
        raise UnsafeFile(f"{OBJECTS_FILE} has no member {name}")
    if len(found) > limit:
        raise UnsafeFile(f"{OBJECTS_FILE} member {name} is larger than {limit} bytes")
    return found
