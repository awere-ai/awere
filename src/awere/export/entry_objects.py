"""Read-only object reader over a verified export container."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from zipfile import ZipInfo

from awere.base.digest import is_digest, sha256_text
from awere.export.sealing import Members
from awere.values.common import CitedObjectReference
from awere.values.errors import ObjectIntegrityError, ObjectNotFoundError
from awere.values.storage import ObjectReader, ObjectStore

MAX_OBJECT_BYTES = 512 << 30
"""The largest object a container may hold (S7 7.4.1)."""


class ExportObjects(ObjectStore):
    def __init__(
        self,
        members: Members,
        *,
        max_bytes: int = MAX_OBJECT_BYTES,
    ):
        self.members = members
        self.max_bytes = max_bytes

    def put(
        self, data: bytes, *, media_type: str | None = None
    ) -> CitedObjectReference:
        raise ObjectIntegrityError("export entry resolver is read-only")

    def get(self, cited_object: CitedObjectReference) -> bytes:
        info = self._member(cited_object)
        assert cited_object.size is not None
        with self.members.open(info) as source:
            data = source.read(cited_object.size + 1)
        if len(data) != cited_object.size or sha256_text(data) != cited_object.digest:
            raise ObjectIntegrityError("export entry dependency digest differs")
        return data

    def open(self, cited_object: CitedObjectReference) -> ObjectReader:
        """A streaming reader of one member; `chunks` verifies digest and size."""
        return _MemberReader(self.members, self._member(cited_object), cited_object)

    def _member(self, cited_object: CitedObjectReference) -> ZipInfo:
        if (
            cited_object.scheme != "awere-object"
            or cited_object.digest != cited_object.locator
            or not is_digest(cited_object.locator)
            or cited_object.size is None
            or not 0 <= cited_object.size <= self.max_bytes
        ):
            raise ObjectIntegrityError("export entry reference identity/size differs")
        path = "objects/sha256-" + cited_object.locator[7:]
        try:
            info = self.members.getinfo(path)
        except KeyError as error:
            raise ObjectNotFoundError("export entry dependency is missing") from error
        if info.file_size != cited_object.size:
            raise ObjectIntegrityError("export entry dependency size differs")
        return info

    def verify(self, cited_object: CitedObjectReference) -> None:
        """Stream the member and check its digest and size; nothing is held whole."""
        with self.open(cited_object) as reader:
            for _ in reader.chunks():
                pass


def member_reader(
    archive: Members, info: ZipInfo, cited_object: CitedObjectReference
) -> ObjectReader:
    """A streaming reader of the run export member `info` that holds `object`;
    `chunks` verifies its digest and size after the last chunk."""
    return _MemberReader(archive, info, cited_object)


class _MemberReader(ObjectReader):
    """Ranged and verified streaming reads of one run export member."""

    def __init__(
        self, archive: Members, info: ZipInfo, cited_object: CitedObjectReference
    ) -> None:
        self._archive = archive
        self._info = info
        self._cited_object = cited_object

    @property
    def size(self) -> int:
        return self._info.file_size

    def read(self, offset: int, length: int) -> bytes:
        with self._archive.open(self._info) as source:
            if source.seekable():
                source.seek(offset)
            else:  # a sealed member decrypts as a stream: skip to the offset
                skipped = 0
                while skipped < offset:
                    chunk = source.read(min(offset - skipped, 1 << 20))
                    if not chunk:
                        return b""
                    skipped += len(chunk)
            return source.read(length)

    def chunks(self, size: int = 1024 * 1024) -> Iterator[bytes]:
        hasher = hashlib.sha256()
        total = 0
        with self._archive.open(self._info) as source:
            while chunk := source.read(size):
                hasher.update(chunk)
                total += len(chunk)
                yield chunk
        if (
            total != self._cited_object.size
            or f"sha256:{hasher.hexdigest()}" != self._cited_object.digest
        ):
            raise ObjectIntegrityError("export entry dependency digest differs")
