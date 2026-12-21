"""An object backend over the repository's `ObjectStore` interface (spec S5 5.10).

The source side only reads (`has` verifies, `open` reads byte ranges), so a
framework can hand over a store opened read-only. The sink side writes the
received chunks through the store's streaming writer (`LocalObjectStore.writer`),
page by page, so no object is held whole in memory either way; the fsync and
publication of each full page run off the event loop. A store without a
writer is fed by spooling the chunks to a file in `spool_directory` and
publishing with `ObjectStore.put`.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.objects import ObjectReader, ObjectWriter
from awere.values.common import CitedObjectReference
from awere.values.errors import ObjectIntegrityError, ObjectNotFoundError
from awere.values.storage import ObjectStore

OBJECT_SCHEME = "awere-object"
"""The scheme of the store's object references (a test keeps it equal to the store's)."""


def cited_object_of(reference: wire.ObjectReference) -> CitedObjectReference:
    return CitedObjectReference(
        OBJECT_SCHEME,
        reference.digest,
        digest=reference.digest,
        media_type=reference.media_type,
        size=reference.size,
    )


class StoreObjectBackend:
    def __init__(
        self, store: ObjectStore, spool_directory: Path, *, read_only: bool = False
    ) -> None:
        self._store = store
        self._spool = spool_directory
        self._read_only = read_only

    def has(self, reference: wire.ObjectReference) -> bool:
        try:
            self._store.verify(cited_object_of(reference))
        except (ObjectNotFoundError, ObjectIntegrityError):
            return False
        return True

    def open(self, reference: wire.ObjectReference) -> ObjectReader | None:
        try:
            return self._store.open(cited_object_of(reference))
        except ObjectNotFoundError:
            return None

    def begin(self, reference: wire.ObjectReference) -> ObjectWriter:
        if self._read_only:
            raise ObjectIntegrityError("a read-only backend takes no objects")
        writer = getattr(self._store, "writer", None)
        if writer is not None:
            # Chunks are written on the event loop: each full page's fsync and
            # publication run in the writer's own thread (commit runs in a worker).
            return _StoreWriter(
                writer(media_type=reference.media_type, background=True), reference
            )
        return _SpoolWriter(self._store, reference, self._spool)


class _StoreWriter:
    """Chunks written through the store's page writer, checked at commit."""

    def __init__(self, writer: Any, reference: wire.ObjectReference) -> None:
        self._writer = writer
        self._reference = reference

    def write(self, data: bytes) -> None:
        self._writer.write(data)

    def commit(self) -> None:
        self._writer.commit(digest=self._reference.digest, size=self._reference.size)

    def abort(self) -> None:
        self._writer.abort()


class _SpoolWriter:
    def __init__(
        self, store: ObjectStore, reference: wire.ObjectReference, spool: Path
    ) -> None:
        self._store = store
        self._reference = reference
        descriptor, name = tempfile.mkstemp(prefix="chunks-", dir=spool)
        self._path = Path(name)
        self._file = os.fdopen(descriptor, "wb")

    def write(self, data: bytes) -> None:
        self._file.write(data)

    def commit(self) -> None:
        try:
            self._file.close()
            data = self._path.read_bytes()
            stored = self._store.put(data, media_type=self._reference.media_type)
            if stored.digest != self._reference.digest:
                raise ObjectIntegrityError("the store hashed the object differently")
        finally:
            self._path.unlink(missing_ok=True)

    def abort(self) -> None:
        self._file.close()
        self._path.unlink(missing_ok=True)
