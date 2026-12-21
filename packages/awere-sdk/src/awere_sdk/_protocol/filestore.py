"""A file-backed object store for the Python SDK host (spec S5 5.10).

Objects live as files in one private directory, so that the bytes of a large object
never have to fit in memory: a received object is written chunk by chunk, an object
that the component sends is read in ranges, and an object built from a file of the
component (`sdk.FileState`) is hashed in a stream and served from that file, with no
copy. A file served in place must be exactly the file that was hashed: its identity
and times are compared when it is opened, and a changed file is reported as
unavailable instead of served.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from awere_sdk._protocol.objects import ObjectReader, ObjectSink, ObjectWriter
from awere_sdk._wire import host_protocol_1 as wire

CHUNK = 1 << 20
"""How much of a file is read at a time."""
type Signature = tuple[int, int, int, int, int]
"""`st_dev`, `st_ino`, `st_size`, `st_mtime_ns` and `st_ctime_ns` of a file."""


class FileChanged(Exception):
    """A file changed while the SDK read it."""

    def __init__(self, path: str) -> None:
        super().__init__(f"{path} changed while it was read")
        self.path = path


def signature_of(status: os.stat_result) -> Signature:
    return (
        status.st_dev,
        status.st_ino,
        status.st_size,
        status.st_mtime_ns,
        status.st_ctime_ns,
    )


def open_regular(path: str) -> tuple[int, os.stat_result]:
    """Open `path` for reading without following a link; return the descriptor and
    its status. A link, a directory or a special file is refused with `OSError`.

    The type is checked with `lstat` before the file is opened, and the file is
    opened non-blocking, so that a FIFO (or a file replaced by one in between) is
    refused and never blocks the capture."""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise OSError(f"{path} is not a regular file")
    descriptor = os.open(
        path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    )
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            raise OSError(f"{path} is not a regular file")
        os.set_blocking(descriptor, True)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor, status


class CredentialInFile(Exception):
    """A file holds the bytes of a granted credential."""

    def __init__(self, path: str) -> None:
        super().__init__("a file holds a granted credential")
        self.path = path


def hash_file(
    path: str, needles: Sequence[bytes] = ()
) -> tuple[str, int, Signature, bool]:
    """The digest of a regular file read in a stream: ``(digest, size, signature,
    executable)``. The file is also searched for each of `needles`.

    Raises:
        FileChanged: The file changed while it was read.
        CredentialInFile: The file holds one of `needles`.
        OSError: The file cannot be read or is not a regular file.
    """
    descriptor, before = open_regular(path)
    try:
        hasher = hashlib.sha256()
        total = 0
        carry = b""
        keep = max((len(n) for n in needles), default=1) - 1
        while True:
            chunk = os.read(descriptor, CHUNK)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
            if needles:
                window = carry + chunk
                if any(needle in window for needle in needles):
                    raise CredentialInFile(path)
                carry = window[len(window) - keep :] if keep else b""
        after = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    if signature_of(before) != signature_of(after) or total != before.st_size:
        raise FileChanged(path)
    return (
        "sha256:" + hasher.hexdigest(),
        total,
        signature_of(before),
        bool(before.st_mode & stat.S_IXUSR),
    )


@dataclass(frozen=True)
class _External:
    path: str
    signature: Signature


class _FileReader:
    def __init__(self, descriptor: int) -> None:
        self._descriptor = descriptor

    def read(self, offset: int, length: int) -> bytes:
        return os.pread(self._descriptor, length, offset)

    def close(self) -> None:
        os.close(self._descriptor)


def is_zero(data: bytes | memoryview) -> bool:
    """Whether `data` is all zero bytes (a hole in a sparse file)."""
    return len(data) > 0 and data == bytes(len(data))


class _FileWriter:
    """A received object, written to a file; runs of zero chunks are left as holes,
    so that a sparse object stays sparse on disk."""

    def __init__(self, backend: FileObjectBackend, digest: str) -> None:
        self._backend = backend
        self._digest = digest
        self._temp = backend._temp_path()
        self._file = open(self._temp, "wb")
        self._size = 0

    def write(self, data: bytes) -> None:
        if is_zero(data):
            self._file.seek(len(data), os.SEEK_CUR)
        else:
            self._file.write(data)
        self._size += len(data)

    def commit(self) -> None:
        self._file.truncate(self._size)
        self._file.close()
        self._backend._publish(self._temp, self._digest)

    def abort(self) -> None:
        self._file.close()
        Path(self._temp).unlink(missing_ok=True)


class _FileSink:
    def __init__(self, backend: FileObjectBackend) -> None:
        self._backend = backend
        self._temp = backend._temp_path()
        self._file = open(self._temp, "wb")
        self._hasher = hashlib.sha256()
        self._size = 0

    def write(self, data: bytes) -> int:
        self._file.write(data)
        self._hasher.update(data)
        self._size += len(data)
        return len(data)

    def flush(self) -> None:
        self._file.flush()

    def finish(self, media_type: str) -> wire.ObjectReference:
        self._file.close()
        digest = "sha256:" + self._hasher.hexdigest()
        self._backend._publish(self._temp, digest)
        return wire.ObjectReference(
            digest=digest, media_type=media_type, size=self._size
        )

    def abort(self) -> None:
        self._file.close()
        Path(self._temp).unlink(missing_ok=True)


class FileObjectBackend:
    """The host's objects as files in a private directory.

    Without `directory`, the backend makes (and `close` removes) a private directory
    under the temporary directory. `reserved` is the directory's real path: the SDK
    leaves it out when it reads or empties a directory of the component.
    """

    def __init__(self, directory: Path | None = None) -> None:
        self._owned = directory is None
        self.directory = (
            Path(tempfile.mkdtemp(prefix=".awere-sdk-"))
            if directory is None
            else directory
        )
        self.directory.mkdir(parents=True, exist_ok=True)
        self.reserved = os.path.realpath(self.directory)
        self._own: set[str] = set()
        self._external: dict[str, _External] = {}
        self._counter = 0

    def close(self) -> None:
        if self._owned:
            shutil.rmtree(self.directory, ignore_errors=True)

    # Internals --------------------------------------------------------------------

    def _temp_path(self) -> str:
        self._counter += 1
        return str(self.directory / f"~{os.getpid()}-{self._counter}.part")

    def _file(self, digest: str) -> str:
        return str(self.directory / digest.replace(":", "-"))

    def _publish(self, temp: str, digest: str) -> None:
        self._external.pop(digest, None)
        os.replace(temp, self._file(digest))
        self._own.add(digest)

    # The engine's interface ---------------------------------------------------------

    def add(
        self,
        data: bytes,
        media_type: str = "application/octet-stream",
        digest: str | None = None,
    ) -> wire.ObjectReference:
        digest = digest or "sha256:" + hashlib.sha256(data).hexdigest()
        if digest not in self._own:
            temp = self._temp_path()
            with open(temp, "wb") as target:
                target.write(data)
            self._publish(temp, digest)
        return wire.ObjectReference(
            digest=digest, media_type=media_type, size=len(data)
        )

    def add_path(
        self,
        path: str,
        media_type: str = "application/octet-stream",
        known: tuple[str, int, tuple[int, ...]] | None = None,
    ) -> wire.ObjectReference:
        """Register a regular file as an object, hashing it in a stream unless
        `known` (``(digest, size, signature)``) says how the file was read. The bytes
        stay in the file: it is read when the object is served, and only while it
        still is the file that was hashed.

        Raises:
            FileChanged: The file changed while it was read.
        """
        if known is None:
            digest, size, signature, _ = hash_file(path)
        else:
            digest, size, found = known
            signature = cast(Signature, found)
        if digest not in self._own:
            self._external[digest] = _External(path, signature)
        return wire.ObjectReference(digest=digest, media_type=media_type, size=size)

    def sink(self) -> ObjectSink:
        return _FileSink(self)

    def holds(self, digest: str) -> bool:
        return digest in self._own or digest in self._external

    def drop(self, digest: str) -> None:
        self._external.pop(digest, None)
        if digest in self._own:
            self._own.discard(digest)
            Path(self._file(digest)).unlink(missing_ok=True)

    def digests(self) -> set[str]:
        return self._own | set(self._external)

    # The exchange's interface -------------------------------------------------------

    def has(self, reference: wire.ObjectReference) -> bool:
        return self.holds(reference.digest)

    def open(self, reference: wire.ObjectReference) -> ObjectReader | None:
        digest = reference.digest
        if digest in self._own:
            try:
                return _FileReader(os.open(self._file(digest), os.O_RDONLY))
            except OSError:
                return None
        external = self._external.get(digest)
        if external is None:
            return None
        try:
            descriptor, status = open_regular(external.path)
        except OSError:
            return None
        if signature_of(status) != external.signature:
            os.close(descriptor)
            return None
        return _FileReader(descriptor)

    def begin(self, reference: wire.ObjectReference) -> ObjectWriter:
        return _FileWriter(self, reference.digest)
