"""The content of a component package and its digest (spec S2 2.3, S5 5.2.1).

The package digest (`content_digest`) is the SHA-256 over a canonical framing of the
component's content, not over the bytes of any tar:

1. the bytes of `manifest.json`, framed as an 8-byte big-endian length and the bytes;
2. each file of the bundle, sorted by path, framed as an 8-byte length and the UTF-8
   path, one byte that is 1 for an executable file and 0 otherwise, an 8-byte length
   and the bytes;
3. each data part, in name order: its files, sorted, framed the same way as the files
   `/data/<name>/<path>`;
4. when present, `conformance.json` framed the same way as the file
   `/conformance.json`, then each file of `conformance-objects.tar`, sorted, as
   `/conformance-objects/<path>`.

No bundle path starts with `/`, so the prefixes are reserved. The same content therefore
has the same digest whatever tool wrote the tars, compressed or not, and in either
form: a development directory has the digest of the package that packing it writes.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
from collections.abc import Callable, Generator, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from awere.base.tar import (
    CHUNK,
    BundleError,
    Member,
    TarBudget,
    TarReader,
    TreeFile,
    open_regular,
    source_entries,
)
from awere.package.layout import (
    BUNDLE_PART,
    DATA_DIRECTORY,
    DATA_FRAME,
    MANIFEST_FILE,
    OBJECTS_FILE,
    OBJECTS_FIX,
    OBJECTS_FRAME,
    OBJECTS_PART,
    SCENARIO_FILE,
    SCENARIO_FRAME,
    Layout,
    data_part,
    is_dot_entry,
)


class FileInfo(Protocol):
    """A file of a bundle, a data part or the objects: its path in the part, whether it
    is executable, and its size."""

    @property
    def path(self) -> str: ...

    @property
    def executable(self) -> bool: ...

    @property
    def size(self) -> int: ...


@dataclass(frozen=True, slots=True)
class DiskFile:
    """A file of a development directory as a `FileInfo`."""

    path: str
    executable: bool
    size: int


type Files = Iterator[tuple[FileInfo, Iterator[bytes]]]


type OnFile = Callable[[str, FileInfo, Iterator[bytes]], Iterator[bytes]]


class Content(Protocol):
    """The content of a component in either form, as the digest reads it."""

    @property
    def data_names(self) -> tuple[str, ...]: ...

    @property
    def scenario(self) -> bool: ...

    def manifest(self) -> contextlib.AbstractContextManager[BinaryIO]: ...

    def part(self, part: str) -> contextlib.AbstractContextManager[Files]:
        """The files of `bundle`, `data/<name>` or `conformance-objects`."""
        ...

    def scenario_file(self) -> contextlib.AbstractContextManager[BinaryIO]: ...


type Opener = Callable[[str], contextlib.AbstractContextManager[BinaryIO]]


class PackedContent:
    """The content of a package: its files opened through `opener`."""

    def __init__(
        self,
        layout: Layout,
        opener: Opener,
        *,
        spool_directory: Path = Path("."),
        budget: TarBudget | None = None,
    ) -> None:
        self.budget = budget or TarBudget()
        self.layout = layout
        self.opener = opener
        self.spool_directory = spool_directory
        self._files = dict(layout.data)
        self._bundle: TarReader | None = None

    @contextlib.contextmanager
    def reuse_bundle(self) -> Iterator[None]:
        """Keep one decoded bundle for hashing and schema inspection."""
        with self._open_tar(self.layout.bundle) as reader:
            self._bundle = reader
            try:
                yield
            finally:
                self._bundle = None

    def _open_tar(self, name: str) -> contextlib.AbstractContextManager[TarReader]:
        return open_tar(
            self.opener, name, budget=self.budget, spool_directory=self.spool_directory
        )

    @property
    def data_names(self) -> tuple[str, ...]:
        return self.layout.data_names

    @property
    def scenario(self) -> bool:
        return self.layout.scenario

    def manifest(self) -> contextlib.AbstractContextManager[BinaryIO]:
        return self.opener(MANIFEST_FILE)

    @contextlib.contextmanager
    def part(self, part: str) -> Iterator[Files]:
        if part == OBJECTS_PART and not self.layout.objects:
            yield iter(())
            return
        name = {BUNDLE_PART: self.layout.bundle, OBJECTS_PART: OBJECTS_FILE}.get(part)
        if name is None:
            name = self._files[part.removeprefix(DATA_DIRECTORY + "/")]
        try:
            source = (
                contextlib.nullcontext(self._bundle)
                if part == BUNDLE_PART and self._bundle is not None
                else self._open_tar(name)
            )
            with source as reader:
                if part.startswith(DATA_DIRECTORY + "/") and not reader.members:
                    raise BundleError(
                        "data_part_empty",
                        f"{name} holds no file; a data part holds files",
                    )
                yield (
                    (member, member_chunks(reader, member, name))
                    for member in reader.members
                )
        except BundleError as error:
            if part != OBJECTS_PART or error.fix is not None:
                raise
            raise BundleError(error.code, error.why, OBJECTS_FIX) from None

    def scenario_file(self) -> contextlib.AbstractContextManager[BinaryIO]:
        return self.opener(SCENARIO_FILE)


def _disk_files(
    root: Path, below: str, where: str, *, empty_refused: bool
) -> Generator[tuple[FileInfo, Iterator[bytes]]]:
    entries = source_entries(root, lambda path, _: not is_dot_entry(path), below=below)
    if empty_refused and not entries:
        raise BundleError(
            "data_part_empty",
            f"{where} holds no file; a data part holds files (a README will do)",
        )
    for entry in entries:
        assert isinstance(entry.source, TreeFile)
        with entry.source.open() as stream:
            size = os.fstat(stream.fileno()).st_size
            yield (
                DiskFile(entry.path, entry.executable, size),
                _stream_chunks(stream),
            )


class DevelopmentContent:
    """The content of a development directory: its `bundle/` and `data/<name>/`
    directories, and its scenario and objects as packing writes them (the scenario's
    bytes and the objects' bytes by member name, made by the caller, which reads the
    scenario)."""

    def __init__(
        self,
        root: Path,
        data_names: tuple[str, ...],
        scenario: bytes | None,
        objects: dict[str, bytes],
    ) -> None:
        self.root = root
        self.data_names = data_names
        self.scenario_bytes = scenario
        self.objects = objects

    @property
    def scenario(self) -> bool:
        return self.scenario_bytes is not None

    def manifest(self) -> contextlib.AbstractContextManager[BinaryIO]:
        return open_regular(self.root / MANIFEST_FILE)

    @contextlib.contextmanager
    def part(self, part: str) -> Iterator[Files]:
        if part == OBJECTS_PART:
            yield (
                (DiskFile(name, False, len(data)), iter((data,)))
                for name, data in sorted(self.objects.items())
            )
            return
        directory = self.root.joinpath(*part.split("/"))
        files = _disk_files(
            self.root, part, f"{directory}", empty_refused=part != BUNDLE_PART
        )
        try:
            yield files
        finally:
            files.close()

    def scenario_file(self) -> contextlib.AbstractContextManager[BinaryIO]:
        assert self.scenario_bytes is not None
        return contextlib.nullcontext(io.BytesIO(self.scenario_bytes))


def _frame_bytes(digest: Any, size: int, chunks: Iterable[bytes]) -> None:
    digest.update(size.to_bytes(8, "big"))
    written = 0
    for chunk in chunks:
        written += len(chunk)
        if written > size:
            break
        digest.update(chunk)
    if written != size:
        raise BundleError("bundle_unreadable", "a file changed while it was read")


def _frame_file(
    digest: Any, path: str, executable: bool, size: int, chunks: Iterable[bytes]
) -> None:
    name = path.encode("utf-8")
    digest.update(len(name).to_bytes(8, "big"))
    digest.update(name)
    digest.update(b"\x01" if executable else b"\x00")
    _frame_bytes(digest, size, chunks)


def _stream_chunks(stream: BinaryIO) -> Iterator[bytes]:
    while chunk := stream.read(CHUNK):
        yield chunk


def _size(stream: BinaryIO) -> int:
    position = stream.seek(0, os.SEEK_END)
    stream.seek(0)
    return position


def read_manifest_bytes(path: Path) -> bytes:
    """Check the loose manifest's size before reading it to inspect the package."""
    with open_regular(path) as stream:
        size = _size(stream)
        TarBudget().charge_tar(size, what="decoded manifest bytes")
        raw = stream.read(size + 1)
    if len(raw) != size:
        raise BundleError("package_unreadable", f"{path} changed while it was read")
    return raw


@contextlib.contextmanager
def open_tar(
    opener: Opener,
    name: str,
    *,
    budget: TarBudget | None = None,
    spool_directory: Path,
) -> Iterator[TarReader]:
    """The tar `name` of a package, read strictly.

    Raises:
        BundleError: it is not in the bundle form.
    """
    with opener(name) as stream:
        try:
            reader = TarReader(
                stream,
                compressed=name.endswith(".gz"),
                budget=budget,
                spool_directory=spool_directory,
            )
        except BundleError as error:
            raise BundleError(error.code, f"{name}: {error.why}", error.fix) from None
        with reader:
            yield reader


def member_chunks(reader: TarReader, member: Member, name: str) -> Iterator[bytes]:
    """The bytes of one file of the tar `name`; a fault names the tar."""
    try:
        yield from reader.chunks(member)
    except BundleError as error:
        raise BundleError(error.code, f"{name}: {error.why}") from None


def content_digest(content: Content, on_file: OnFile | None = None) -> str:
    """`sha256:` and the hex digest of a component's content in either form (module
    docstring). `on_file` sees each file of the bundle and of the data parts on its way
    into the digest (the framework's unpacking writes them).

    Raises:
        BundleError: a tar is not in the bundle form, or a data part is empty.
        OSError: a file cannot be read.
    """
    digest = hashlib.sha256()
    packed = isinstance(content, PackedContent)
    budget = content.budget if packed else TarBudget()

    def document_size(stream: BinaryIO) -> int:
        size = _size(stream)
        budget.charge_tar(size, what="decoded package bytes")
        return size

    with content.manifest() as stream:
        _frame_bytes(digest, document_size(stream), _stream_chunks(stream))
    parts = [(BUNDLE_PART, "")] + [
        (data_part(name), f"{DATA_FRAME}{name}/") for name in content.data_names
    ]
    for part, prefix in parts:
        with content.part(part) as files:
            for info, chunks in files:
                if not packed:
                    budget.charge_tar(info.size, what="decoded package bytes")
                passed = chunks if on_file is None else on_file(part, info, chunks)
                _frame_file(
                    digest, prefix + info.path, info.executable, info.size, passed
                )
    if content.scenario:
        with content.scenario_file() as stream:
            _frame_file(
                digest,
                SCENARIO_FRAME,
                False,
                document_size(stream),
                _stream_chunks(stream),
            )
        with content.part(OBJECTS_PART) as files:
            for info, chunks in files:
                if not packed:
                    budget.charge_tar(info.size, what="decoded package bytes")
                _frame_file(
                    digest,
                    OBJECTS_FRAME + info.path,
                    info.executable,
                    info.size,
                    chunks,
                )
    return f"sha256:{digest.hexdigest()}"
