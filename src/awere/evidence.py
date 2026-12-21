"""Verified, bounded, read-only traversal of the evidence in a run export (S2 2.8, S7A
7A.2)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import cast

from awere.base.canonical import canonical_bytes, require_canonical_json
from awere.base.digest import sha256_text
from awere.base.viewfiles import ViewFile
from awere.export.run_export import RunExportError
from awere.export.verification import VerifiedRunExport, open_verified_run_export
from awere.export_key import export_key
from awere.storage.objects.store import OBJECT_SCHEME
from awere.values.common import (
    CitedObjectReference,
    FrozenMap,
    JsonValue,
    freeze_portable,
)
from awere.values.errors import StorageError
from awere.values.storage import ObjectReader

__all__ = [
    "CitedObjectReference",
    "EvidenceError",
    "EvidenceKind",
    "EvidenceObjectReference",
    "EvidenceReader",
    "EvidenceRecord",
    "EvidenceReference",
    "JsonValue",
    "ObjectReader",
    "open_evidence",
]


class EvidenceError(ValueError):
    """Portable evidence is malformed, mismatched, unavailable, or closed."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class EvidenceKind(StrEnum):
    """Typed record families that a run export holds.

    A contract 1.0 run export holds two: each run's metadata records (its run
    and attempt records) and the records of every attempt's journal. Component
    evidence is the `run.evidence` journal records; checkpoints are the objects
    that `run.checkpoint_published` records own.
    """

    METADATA = "metadata"
    JOURNAL_RECORD = "journal_record"


@dataclass(frozen=True, slots=True)
class EvidenceReference:
    """Portable identity of one exact record in one exact evidence run export."""

    content_root: str
    kind: EvidenceKind
    entry_digest: str
    ordinal: int
    record_digest: str
    stream_id: str | None = None

    def __post_init__(self) -> None:
        _digest(self.content_root, "evidence content root")
        if not isinstance(self.kind, EvidenceKind):
            raise EvidenceError("evidence reference kind is invalid")
        _digest(self.entry_digest, "evidence entry digest")
        if type(self.ordinal) is not int or self.ordinal < 1:
            raise EvidenceError("evidence record ordinal must be positive")
        _digest(self.record_digest, "evidence record digest")
        if self.stream_id is not None:
            _portable_text(self.stream_id, "evidence stream identity")

    def document(self) -> Mapping[str, JsonValue]:
        """Canonical portable identity document."""
        return FrozenMap(
            {
                "content_root": self.content_root,
                "kind": self.kind.value,
                "entry_digest": self.entry_digest,
                "ordinal": self.ordinal,
                "record_digest": self.record_digest,
                "stream_id": self.stream_id,
            }
        )

    def canonical_bytes(self) -> bytes:
        """Canonical JSON bytes of this reference."""
        return canonical_bytes(self.document())

    @classmethod
    def from_json_bytes(cls, data: bytes) -> EvidenceReference:
        """Parse one canonical portable reference without resolving it."""
        try:
            raw = require_canonical_json(data)
            if not isinstance(raw, dict) or set(raw) != {
                "content_root",
                "kind",
                "entry_digest",
                "ordinal",
                "record_digest",
                "stream_id",
            }:
                raise EvidenceError("evidence reference fields are not exact")
            return cls(
                cast(str, raw["content_root"]),
                EvidenceKind(cast(str, raw["kind"])),
                cast(str, raw["entry_digest"]),
                cast(int, raw["ordinal"]),
                cast(str, raw["record_digest"]),
                cast(str | None, raw["stream_id"]),
            )
        except EvidenceError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise EvidenceError("evidence reference is malformed") from error


@dataclass(frozen=True, slots=True)
class EvidenceObjectReference:
    """Portable identity of one embedded content-addressed evidence object."""

    content_root: str
    digest: str
    size: int
    media_types: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _digest(self.content_root, "evidence content root")
        _digest(self.digest, "evidence object digest")
        if type(self.size) is not int or self.size < 0:
            raise EvidenceError("evidence object byte size must be nonnegative")
        if (
            not isinstance(self.media_types, tuple)
            or tuple(sorted(set(self.media_types))) != self.media_types
            or not all(
                _portable_text(value, "evidence object media type") == value
                for value in self.media_types
            )
        ):
            raise EvidenceError("evidence object media types are invalid")

    def document(self) -> Mapping[str, JsonValue]:
        """Canonical portable object identity document."""
        return FrozenMap(
            {
                "content_root": self.content_root,
                "digest": self.digest,
                "size": self.size,
                "media_types": self.media_types,
            }
        )

    def canonical_bytes(self) -> bytes:
        """Canonical JSON bytes of this reference."""
        return canonical_bytes(self.document())

    @classmethod
    def from_json_bytes(cls, data: bytes) -> EvidenceObjectReference:
        """Parse one canonical portable object reference without resolving it."""
        try:
            raw = require_canonical_json(data)
            if not isinstance(raw, dict) or set(raw) != {
                "content_root",
                "digest",
                "size",
                "media_types",
            }:
                raise EvidenceError("evidence object reference fields are not exact")
            media_types = raw["media_types"]
            if not isinstance(media_types, list):
                raise EvidenceError("evidence object media types must be an array")
            return cls(
                cast(str, raw["content_root"]),
                cast(str, raw["digest"]),
                cast(int, raw["size"]),
                tuple(cast(list[str], media_types)),
            )
        except EvidenceError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise EvidenceError("evidence object reference is malformed") from error


@dataclass(frozen=True, slots=True, init=False)
class EvidenceRecord:
    """Framework-created verified record; direct construction is rejected."""

    reference: EvidenceReference
    document: Mapping[str, JsonValue]

    def __init__(self) -> None:
        raise EvidenceError(
            "evidence records are created only by a verified run export"
        )

    @classmethod
    def _from_verified(
        cls, reference: EvidenceReference, document: FrozenMap
    ) -> EvidenceRecord:
        value = object.__new__(cls)
        object.__setattr__(value, "reference", reference)
        object.__setattr__(value, "document", document)
        return value


class EvidenceReader:
    """Closeable owner of one verified run export."""

    def __init__(
        self,
        path: Path,
        *,
        expected_content_root: str | None = None,
        key: str | None = None,
    ) -> None:
        self._owner: VerifiedRunExport | None = None
        if Path(path).is_dir():
            raise EvidenceError(
                "evidence is read from a run export file; a directory (a working "
                "store) is not read here, export its run first"
            )
        try:
            self._owner = open_verified_run_export(
                path, expected_content_root=expected_content_root, key=export_key(key)
            )
        except RunExportError as error:
            raise EvidenceError(str(error)) from error

    def __enter__(self) -> EvidenceReader:
        self._require_owner()
        return self

    def __exit__(self, *unused: object) -> None:
        self.close()

    @property
    def content_root(self) -> str:
        """Verified scientific content identity of this run export."""
        return self._require_owner().report.content_root

    @property
    def protect_data(self) -> bool:
        """Verified protection decision of the run export."""
        return self._require_owner().report.protect_data

    @property
    def project_protect_data(self) -> bool:
        """Project setting recorded at export time."""
        return self._require_owner().report.project_protect_data

    @property
    def completeness(self) -> Mapping[str, JsonValue]:
        """Verified portable completeness classification and payload coverage."""
        return self._require_owner().report.completeness

    @property
    def counts(self) -> Mapping[str, JsonValue]:
        """Verified typed evidence-family counts."""
        return self._require_owner().report.counts

    @property
    def warnings(self) -> tuple[Mapping[str, JsonValue], ...]:
        """Verified structural availability warnings."""
        return self._require_owner().report.warnings

    @property
    def run_id(self) -> str:
        """The identity of the one complete run the run export holds."""
        return str(self._require_owner().run_document()["run_id"])

    def records(
        self,
        *,
        kind: EvidenceKind | None = None,
        stream_id: str | None = None,
    ) -> Iterator[EvidenceRecord]:
        """Stream verified records, optionally restricted by kind and stream."""
        if kind is not None and not isinstance(kind, EvidenceKind):
            raise EvidenceError("evidence kind filter is invalid")
        if stream_id is not None:
            _portable_text(stream_id, "evidence stream filter")
        owner = self._require_owner()
        try:
            for (
                raw_kind,
                raw_stream,
                ordinal,
                entry_digest,
                document,
            ) in owner.iter_records(
                kind.value if kind is not None else None, stream_id
            ):
                typed_kind = EvidenceKind(raw_kind)
                frozen = FrozenMap(document)
                reference = EvidenceReference(
                    owner.report.content_root,
                    typed_kind,
                    entry_digest,
                    ordinal,
                    sha256_text(canonical_bytes(frozen)),
                    raw_stream,
                )
                yield EvidenceRecord._from_verified(reference, frozen)
        except EvidenceError:
            raise
        except (RunExportError, TypeError, ValueError) as error:
            raise EvidenceError(str(error)) from error

    def resolve(self, reference: EvidenceReference) -> EvidenceRecord:
        """Resolve one exact record reference against this exact run export root."""
        if not isinstance(reference, EvidenceReference):
            raise EvidenceError("evidence reference has the wrong type")
        if reference.content_root != self.content_root:
            raise EvidenceError("evidence reference belongs to another content root")
        for record in self.records(kind=reference.kind, stream_id=reference.stream_id):
            if record.reference.ordinal != reference.ordinal:
                continue
            if record.reference != reference:
                raise EvidenceError("evidence record differs from its exact reference")
            return record
        raise EvidenceError("evidence record is absent from the run export")

    def objects(self) -> Iterator[EvidenceObjectReference]:
        """Stream immutable references to embedded content-addressed objects."""
        owner = self._require_owner()
        try:
            for document in owner.object_documents():
                media_types = document["media_types"]
                if not isinstance(media_types, list):
                    raise EvidenceError("embedded object media types are malformed")
                yield EvidenceObjectReference(
                    owner.report.content_root,
                    cast(str, document["digest"]),
                    cast(int, document["size"]),
                    tuple(cast(list[str], media_types)),
                )
        except EvidenceError:
            raise
        except (RunExportError, TypeError, ValueError) as error:
            raise EvidenceError(str(error)) from error

    def read_object(
        self, reference: EvidenceObjectReference, *, max_bytes: int
    ) -> bytes:
        """Read one exact embedded object subject to an explicit byte ceiling."""
        if not isinstance(reference, EvidenceObjectReference):
            raise EvidenceError("evidence object reference has the wrong type")
        if reference.content_root != self.content_root:
            raise EvidenceError("evidence object belongs to another content root")
        try:
            raw = self._require_owner().object_document(reference.digest)
        except RunExportError as error:
            raise EvidenceError(str(error)) from error
        if raw is None:
            raise EvidenceError("evidence object is absent from the run export")
        exact = EvidenceObjectReference(
            self.content_root,
            cast(str, raw["digest"]),
            cast(int, raw["size"]),
            tuple(cast(list[str], raw["media_types"])),
        )
        if exact != reference:
            raise EvidenceError("evidence object differs from its exact reference")
        try:
            return self._require_owner().read_object(reference.digest, max_bytes)
        except RunExportError as error:
            raise EvidenceError(str(error)) from error

    def read_cited_object(
        self, cited_object: CitedObjectReference, *, max_bytes: int
    ) -> bytes:
        """Read the exact stored bytes of one object that a record cites.

        The object's digest, size and media type are verified against
        `cited_object`, and its stored size must not exceed `max_bytes`.

        Raises:
            EvidenceError: If the object is absent or not cited, differs from
                the reference (size or media type) or exceeds the ceiling.
        """
        self._cited_object_check(cited_object, max_bytes)
        return self.read_object(
            self._export_reference(cited_object), max_bytes=max_bytes
        )

    def open_cited_object(self, cited_object: CitedObjectReference) -> ObjectReader:
        """A streaming reader of one object that a record cites, verified as
        `read_cited_object` verifies it; the chunks are checked against the digest and
        size after the last one, so no object is held whole.

        Raises:
            EvidenceError: If the object is absent or not cited, or differs from
                the reference (size or media type).
        """
        if (
            not isinstance(cited_object, CitedObjectReference)
            or cited_object.size is None
        ):
            raise EvidenceError("evidence object reference has the wrong type")
        self._cited_object_check(cited_object, max(cited_object.size, 1))
        reference = self._export_reference(cited_object)
        try:
            return self._require_owner().open_object(reference.digest)
        except RunExportError as error:
            raise EvidenceError(str(error)) from error

    def read_cited_document(
        self, cited_object: CitedObjectReference, *, max_bytes: int
    ) -> JsonValue:
        """Hydrate one cited structured JSON object, bounding stored and logical size.

        A raw canonical JSON object and a shared-JSON document (retained private
        response evidence, locks) are both returned as the complete portable
        value. `max_bytes` bounds the stored bytes and the logical bytes after
        unpacking.
        """
        self._cited_object_check(cited_object, max_bytes)
        try:
            data = self.read_cited_object(cited_object, max_bytes=max_bytes)
            return freeze_portable(require_canonical_json(data))
        except EvidenceError:
            raise
        except (StorageError, TypeError, ValueError) as error:
            raise EvidenceError(
                "evidence object is not canonical portable JSON"
            ) from error

    @staticmethod
    def _cited_object_check(cited_object: CitedObjectReference, max_bytes: int) -> None:
        if not isinstance(cited_object, CitedObjectReference):
            raise EvidenceError("evidence object reference has the wrong type")
        if cited_object.scheme != OBJECT_SCHEME or cited_object.digest is None:
            raise EvidenceError("evidence reference is not a stored object")
        if type(max_bytes) is not int or max_bytes < 1:
            raise EvidenceError("evidence byte ceiling must be positive")
        if cited_object.size is None or cited_object.size > max_bytes:
            raise EvidenceError("evidence object exceeds the byte ceiling")

    def _export_reference(
        self, cited_object: CitedObjectReference
    ) -> EvidenceObjectReference:
        owner = self._require_owner()
        try:
            raw = owner.object_document(cast(str, cited_object.digest))
        except RunExportError as error:
            raise EvidenceError(str(error)) from error
        if raw is None:
            raise EvidenceError("evidence object is absent from the run export")
        media_types = tuple(cast(list[str], raw["media_types"]))
        _require_cited(cited_object, cast(int, raw["size"]), media_types)
        return EvidenceObjectReference(
            owner.report.content_root,
            cast(str, raw["digest"]),
            cast(int, raw["size"]),
            media_types,
        )

    def view_files(self) -> list[ViewFile]:
        """The view files the run export carries (S8 8.2): not evidence, and not
        covered by its content root."""
        return self._require_owner().view_files()

    def schema_documents(self) -> list[tuple[str, bytes]]:
        """The verified schemas the run export carries:
        `(<id>/<major>.<minor>.json, bytes)`."""
        return self._require_owner().schema_documents()

    def close(self) -> None:
        """Release the retained run export and file descriptor; repeated calls are safe."""
        owner = self._owner
        self._owner = None
        if owner is not None:
            owner.close()

    def _require_owner(self) -> VerifiedRunExport:
        owner = self._owner
        if owner is None:
            raise EvidenceError("evidence run export is closed")
        return owner


def _require_cited(
    cited_object: CitedObjectReference, size: int, media_types: tuple[str, ...]
) -> None:
    """Refuse a reference whose size or media type its cited object does not have."""
    if size != cited_object.size or (
        cited_object.media_type is not None
        and cited_object.media_type not in media_types
    ):
        raise EvidenceError("evidence object differs from its reference")


def open_evidence(
    path: Path,
    *,
    expected_content_root: str | None = None,
    key: str | None = None,
) -> EvidenceReader:
    """Open and fully verify one current-version run export.

    An encrypted run export needs its master key (`key`): 64 hexadecimal digits.
    A key that is not that raises `Refused` (`key_invalid`).
    """
    return EvidenceReader(path, expected_content_root=expected_content_root, key=key)


def _digest(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 71
        or not value.startswith("sha256:")
    ):
        raise EvidenceError(f"{label} must be a canonical SHA-256 identity")
    try:
        bytes.fromhex(value[7:])
    except ValueError as error:
        raise EvidenceError(f"{label} must be a canonical SHA-256 identity") from error
    if value[7:] != value[7:].lower():
        raise EvidenceError(f"{label} must be a canonical SHA-256 identity")
    return value


def _portable_text(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(ord(character) < 32 for character in value)
    ):
        raise EvidenceError(f"{label} must be nonempty portable text")
    return value
