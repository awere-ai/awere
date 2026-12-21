"""Reading the objects of a run: the bounded reader of a run export, and the verified bytes
of one object or one snapshot entry (S7 7.4)."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from typing import NoReturn

from awere.attempt.snapshots import BinaryEntry
from awere.base.canonical import JsonValue
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.base.schema import ObjectReference
from awere.evidence import EvidenceError, EvidenceReader
from awere.export.run_export import RunExportError
from awere.storage.objects.store import OBJECT_SCHEME
from awere.values.common import CitedObjectReference
from awere.values.errors import StorageError
from awere.values.storage import ObjectReader, ObjectStore

MAX_DOCUMENT_BYTES = 64 * 1024 * 1024
"""The largest document or object that a run export source reads at once."""


def _cited_object_of(
    ref: ObjectReference | Mapping[str, JsonValue],
) -> CitedObjectReference:
    """The stored-object reference of an `ObjectReference` or a ``ref`` mapping."""
    if isinstance(ref, ObjectReference):
        digest, size, media_type = ref.digest, ref.size, ref.media_type
    elif isinstance(ref, Mapping) and {"digest", "size"} <= set(ref):
        digest, size, media_type = ref["digest"], ref["size"], ref.get("media_type")
    else:
        digest = size = media_type = None
    if (
        not isinstance(digest, str)
        or type(size) is not int
        or size < 0
        or not (media_type is None or (isinstance(media_type, str) and media_type))
    ):
        refuse(
            "object_reference_invalid",
            "reading an object",
            f"{ref!r} is not an object reference",
            "pass an `ObjectReference`, or the `ref` mapping of an entry of "
            "`OutputRecord.objects` ({'digest', 'size', 'media_type'})",
            RefusalClass.VALIDITY,
        )
    return CitedObjectReference(
        OBJECT_SCHEME, digest, digest=digest, media_type=media_type, size=size
    )


def read_object(
    objects: ObjectStore, ref: ObjectReference | Mapping[str, JsonValue], what: str
) -> bytes:
    cited_object = _cited_object_of(ref)
    try:
        if isinstance(objects, ExportObjects):
            return objects.read(cited_object)
        return objects.get(cited_object)
    except (StorageError, EvidenceError, OSError) as error:
        refuse(
            "object_unknown",
            what,
            f"the object {cited_object.digest} cannot be read from this run: {error}",
            "name an object of this run, for example one in `OutputRecord.objects`",
            RefusalClass.VALIDITY,
        )


def copy_object(
    objects: ObjectStore,
    ref: ObjectReference | Mapping[str, JsonValue],
    write: Callable[[bytes], object],
    what: str,
) -> None:
    """Stream the bytes of one object into `write`, verified against its digest and
    size after the last chunk; the object is never held whole."""
    cited_object = _cited_object_of(ref)
    unreadable = (StorageError, EvidenceError, RunExportError, OSError)
    try:
        reader = objects.open(cited_object)
        chunks = reader.chunks()
    except unreadable as error:
        _unreadable_object(cited_object, what, error)
    with reader:
        while True:
            try:
                chunk = next(chunks)
            except StopIteration:
                break
            except unreadable as error:
                _unreadable_object(cited_object, what, error)
            write(chunk)  # an error of the writer is the caller's, not the run's


def _unreadable_object(
    cited_object: CitedObjectReference, what: str, error: Exception
) -> NoReturn:
    refuse(
        "object_unknown",
        what,
        f"the object {cited_object.digest} cannot be read from this run: {error}",
        "name an object of this run, for example one in `OutputRecord.objects`",
        RefusalClass.VALIDITY,
    )


def entry_reader(objects: ObjectStore, entry: object) -> Callable[[], bytes]:
    """Read the object of a binary entry, verified; a JSON entry reads nothing."""

    def read() -> bytes:
        assert isinstance(entry, BinaryEntry)
        ref = {
            "digest": entry.digest,
            "media_type": entry.media_type,
            "size": entry.size,
        }
        return read_object(objects, ref, "reading a snapshot entry")

    return read


class ExportObjects(ObjectStore):
    """The objects of an opened run export, verified against their digests."""

    def __init__(self, evidence: EvidenceReader) -> None:
        self._evidence = evidence

    def put(
        self, data: bytes, *, media_type: str | None = None
    ) -> CitedObjectReference:
        raise StorageError("a run export is read-only")

    def get(self, cited_object: CitedObjectReference) -> bytes:
        return self.read(cited_object, MAX_DOCUMENT_BYTES)

    def read(
        self, cited_object: CitedObjectReference, max_bytes: int | None = None
    ) -> bytes:
        # The digest and size are verified; the media type is not part of an
        # object's identity. An object read by its reference is bounded by its size.
        plain = dataclasses.replace(cited_object, media_type=None)
        if max_bytes is None:
            assert cited_object.size is not None
            max_bytes = cited_object.size
        return self._evidence.read_cited_object(plain, max_bytes=max_bytes)

    def open(self, cited_object: CitedObjectReference) -> ObjectReader:
        """A streaming reader: large objects are never held whole."""
        plain = dataclasses.replace(cited_object, media_type=None)
        return self._evidence.open_cited_object(plain)

    def verify(self, cited_object: CitedObjectReference) -> None:
        with self.open(cited_object) as reader:
            for _ in reader.chunks():
                pass
