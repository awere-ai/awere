"""The tar file of a captured output directory (S7A, Output directory tar).

A deterministic POSIX pax tar of regular files and directories only, depth first in
name order, with mtime 0, owner 0, empty user and group names, modes 0644 for files and
0755 for executable files and directories. Links, FIFOs and sockets are left out and
reported; link targets retain the tree's canonical byte escape. Member names use their
raw bytes, as pax binary text (`hdrcharset=BINARY`) when not UTF-8. The same tree gives
the same bytes: nothing depends on the host, the clock or the original files' bits
beyond the execute bit.
"""

from __future__ import annotations

import hashlib
import os
import tarfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import BinaryIO, cast

from awere.base.tar import DIRECTORY_MODE, EXECUTABLE_MODE, FILE_MODE
from awere.directories.tree import Directory, Node, object_of, raw_name
from awere.schemas.documents import name_display, name_text
from awere.values.storage import ObjectStore


@dataclass(frozen=True, slots=True)
class TarReport:
    """What a tar file holds and what it leaves out."""

    files: int
    directories: int
    bytes: int
    """The size of the files' content, not of the tar file."""
    tar: str
    """The digest of the tar file."""
    omitted: tuple[Mapping[str, str], ...] = field(default=())
    """Each link, FIFO and socket left out: `{path, kind}`, and a link's escaped `target`."""


class _Hashing:
    """A write-only stream that hashes what it passes on."""

    def __init__(self, stream: BinaryIO) -> None:
        self.stream = stream
        self.hash = hashlib.sha256()
        self.written = 0

    def write(self, data: bytes) -> int:
        self.hash.update(data)
        self.written += len(data)
        return self.stream.write(data)

    def tell(self) -> int:
        return self.written

    def flush(self) -> None:
        self.stream.flush()


class _Chunks:
    """A file-like over the chunks of an object, for `tarfile`."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self.chunks = chunks
        self.rest = b""

    def read(self, size: int = -1) -> bytes:
        while size < 0 or len(self.rest) < size:
            more = next(self.chunks, None)
            if more is None:
                break
            self.rest += more
        if size < 0:
            size = len(self.rest)
        given, self.rest = self.rest[:size], self.rest[size:]
        return given


def _info(path: str, kind: bytes, mode: int, size: int = 0) -> tarfile.TarInfo:
    info = tarfile.TarInfo(path)
    info.type = kind
    info.mode = mode
    info.size = size
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def _entries(directory: Directory, prefix: str = "") -> Iterator[tuple[str, Node]]:
    """Walk with raw names, converting each component once, without a flat index."""
    for node in directory.entries:
        text = cast(str, node["name"])
        name = os.fsdecode(raw_name(text))
        path = f"{prefix}/{name}" if prefix else name
        yield path, node
        if node["kind"] == "directory":
            yield from _entries(directory.children[text], path)


class _TarWriter(tarfile.TarFile):
    # TarFile retains every member by default, even when writing a stream.
    members: list[tarfile.TarInfo]


def write_tree_tar(
    stream: BinaryIO, nodes: Directory, objects: ObjectStore
) -> TarReport:
    """Write the checked hierarchy to `stream`, retaining only the current path.

    Raises:
        ObjectNotFoundError, ObjectIntegrityError: the store cannot give a file.
    """
    target = _Hashing(stream)
    files = directories = size = 0
    omitted: list[Mapping[str, str]] = []
    with _TarWriter(
        fileobj=cast(BinaryIO, target),
        mode="w",
        format=tarfile.PAX_FORMAT,
        encoding="utf-8",
    ) as writer:
        for name, node in _entries(nodes):
            kind = node["kind"]
            if kind == "directory":
                writer.addfile(_info(name, tarfile.DIRTYPE, DIRECTORY_MODE))
                directories += 1
            elif kind == "file":
                reference = object_of(node)
                mode = EXECUTABLE_MODE if cast(int, node["mode"]) & 0o111 else FILE_MODE
                with objects.open(reference) as reader:
                    writer.addfile(
                        _info(name, tarfile.REGTYPE, mode, cast(int, reference.size)),
                        cast(BinaryIO, _Chunks(reader.chunks())),
                    )
                files += 1
                size += cast(int, reference.size)
            else:
                left = {
                    "path": name_display(name_text(os.fsencode(name))),
                    "kind": cast(str, kind),
                }
                if kind == "link":
                    left["target"] = cast(str, node["target"])
                omitted.append(left)
            writer.members.clear()
    return TarReport(
        files, directories, size, f"sha256:{target.hash.hexdigest()}", tuple(omitted)
    )
