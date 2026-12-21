"""Backend-neutral durable storage identities, records, and narrow interfaces (S7 7.4.1)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum

from awere.base.canonical import canonical_bytes
from awere.base.limits import EXPORT_STRUCTURAL_LIMIT
from awere.values.common import CitedObjectReference, FrozenMap, Sha256Digest
from awere.values.errors import ContractValidationError, ObjectIntegrityError


@dataclass(frozen=True, slots=True)
class _StorageIdentity:
    value: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.value, str)
            or not self.value
            or self.value != self.value.strip()
            or any(ord(character) < 32 for character in self.value)
        ):
            raise ContractValidationError(
                "storage identity must be nonempty portable text"
            )


@dataclass(frozen=True, slots=True)
class RunId(_StorageIdentity):
    """Identity of one run: one trajectory with a lock and an origin."""


@dataclass(frozen=True, slots=True)
class AttemptId(_StorageIdentity):
    """Stable identity of one attempt to execute a run."""


@dataclass(frozen=True, slots=True)
class JournalStreamId(_StorageIdentity):
    """Stable identity of one append-only journal stream."""


type MetadataIdentity = RunId | AttemptId


class MetadataKind(StrEnum):
    """Closed kinds of transactionally mutable administrative metadata."""

    RUN = "run"
    ATTEMPT = "attempt"


RUN_METADATA_VERSION = 1


@dataclass(frozen=True, slots=True)
class MetadataRecord:
    """Versioned mutable administrative value at one optimistic revision."""

    identity: MetadataIdentity
    kind: MetadataKind
    revision: int
    created_at_unix_ns: int
    updated_at_unix_ns: int
    payload: FrozenMap
    record_version: int = 1

    def __post_init__(self) -> None:
        expected = {MetadataKind.RUN: RunId, MetadataKind.ATTEMPT: AttemptId}[self.kind]
        if not isinstance(self.identity, expected):
            raise ContractValidationError("metadata identity and kind differ")
        _validate_version(self.record_version)
        if type(self.revision) is not int or self.revision < 1:
            raise ContractValidationError("metadata revision must be positive")
        _validate_unix_time(self.created_at_unix_ns)
        _validate_unix_time(self.updated_at_unix_ns)
        if self.updated_at_unix_ns < self.created_at_unix_ns:
            raise ContractValidationError("metadata update precedes creation")
        if not isinstance(self.payload, FrozenMap):
            object.__setattr__(self, "payload", FrozenMap(self.payload))


@dataclass(frozen=True, slots=True)
class JournalRecord:
    """One authoritative immutable append in an ordered journal stream."""

    stream_id: JournalStreamId
    sequence: int
    record_type: str
    payload: FrozenMap
    payload_digest: Sha256Digest
    created_at_unix_ns: int
    record_version: int = 1

    def __post_init__(self) -> None:
        self._validate_fields()
        if self.payload_digest != digest_journal_payload(self.payload):
            raise ContractValidationError("journal payload digest differs")

    def _validate_fields(self) -> None:
        if type(self.sequence) is not int or self.sequence < 1:
            raise ContractValidationError("journal sequence must be positive")
        _validate_name(self.record_type, "journal record type")
        _validate_version(self.record_version)
        _validate_unix_time(self.created_at_unix_ns)
        if not isinstance(self.payload, FrozenMap):
            raise ContractValidationError("journal payload must be a mapping")

    @classmethod
    def from_stored(
        cls,
        stream_id: JournalStreamId,
        sequence: int,
        record_type: str,
        payload: FrozenMap,
        payload_digest: Sha256Digest,
        created_at_unix_ns: int,
        record_version: int,
    ) -> JournalRecord:
        """A record read back from a store whose `payload` was decoded from bytes that
        the caller checked to be canonical and to have the digest `payload_digest`.

        Every other check of the constructor is made. Only the digest of the frozen
        payload is not computed again: it is the digest of those bytes."""
        record = object.__new__(cls)
        for name, value in (
            ("stream_id", stream_id),
            ("sequence", sequence),
            ("record_type", record_type),
            ("payload", payload),
            ("payload_digest", payload_digest),
            ("created_at_unix_ns", created_at_unix_ns),
            ("record_version", record_version),
        ):
            object.__setattr__(record, name, value)
        record._validate_fields()
        return record


@dataclass(frozen=True, slots=True)
class JournalStreamSummary:
    """Stable read-only identity and cut summary for one journal stream."""

    stream_id: JournalStreamId
    record_count: int
    last_sequence: int

    def __post_init__(self) -> None:
        if not isinstance(self.stream_id, JournalStreamId):
            raise ContractValidationError("journal summary stream identity is invalid")
        if type(self.record_count) is not int or self.record_count < 1:
            raise ContractValidationError("journal summary count must be positive")
        if type(self.last_sequence) is not int or self.last_sequence < 1:
            raise ContractValidationError("journal summary cut must be positive")
        if self.record_count != self.last_sequence:
            raise ContractValidationError(
                "journal summary requires a contiguous stream"
            )


class MetadataStore(ABC):
    """Backend-neutral transactionally mutable metadata boundary."""

    @abstractmethod
    def create(
        self, kind: MetadataKind, identity: MetadataIdentity, payload: FrozenMap
    ) -> MetadataRecord:
        """Create a new record at revision one."""

    @abstractmethod
    def get(
        self, kind: MetadataKind, identity: MetadataIdentity
    ) -> MetadataRecord | None:
        """Return one current record, or ``None`` when absent."""

    @abstractmethod
    def list(self, kind: MetadataKind | None = None) -> tuple[MetadataRecord, ...]:
        """List current records in stable kind/identity order."""

    @abstractmethod
    def update(
        self,
        kind: MetadataKind,
        identity: MetadataIdentity,
        payload: FrozenMap,
        *,
        expected_revision: int,
    ) -> MetadataRecord:
        """Replace payload only when the optimistic revision matches."""


class JournalStore(ABC):
    """Backend-neutral append-only journal boundary."""

    @abstractmethod
    def append(
        self,
        stream_id: JournalStreamId,
        record_type: str,
        payload: FrozenMap,
        *,
        record_version: int = 1,
    ) -> JournalRecord:
        """Append with the next authoritative sequence in the active transaction."""

    @abstractmethod
    def read(
        self,
        stream_id: JournalStreamId,
        *,
        start_sequence: int = 1,
        stop_sequence: int | None = None,
    ) -> tuple[JournalRecord, ...]:
        """Read a stable inclusive sequence range in ascending order."""

    def latest(
        self,
        stream_id: JournalStreamId,
        *,
        record_types: tuple[str, ...] = (),
    ) -> JournalRecord | None:
        """Read the latest matching record, with a compatibility scan fallback."""
        kinds = tuple(record_types)
        if any(not isinstance(value, str) or not value for value in kinds):
            raise ValueError("journal record types must be nonempty text")
        if len(set(kinds)) != len(kinds):
            raise ValueError("journal record types must be unique")
        records = self.read(stream_id)
        if not kinds:
            return records[-1] if records else None
        selected = frozenset(kinds)
        return next(
            (record for record in reversed(records) if record.record_type in selected),
            None,
        )

    @abstractmethod
    def list_streams(self) -> tuple[JournalStreamSummary, ...]:
        """List nonempty streams with their stable current cuts."""


def bounded_document(
    get: Callable[[CitedObjectReference], bytes], cited_object: CitedObjectReference
) -> bytes:
    """Read an object whose checked size fits the structural document limit."""
    if (
        cited_object.size is None
        or not 0 <= cited_object.size <= EXPORT_STRUCTURAL_LIMIT
    ):
        raise ObjectIntegrityError("structural object has an absent or over-limit size")
    data = get(cited_object)
    if len(data) > EXPORT_STRUCTURAL_LIMIT:
        raise ObjectIntegrityError("structural object exceeds the bounded limit")
    return data


class ObjectStore(ABC):
    """Backend-neutral immutable content-addressed byte-object boundary."""

    @abstractmethod
    def put(
        self, data: bytes, *, media_type: str | None = None
    ) -> CitedObjectReference:
        """Durably publish exact bytes and return their canonical reference."""

    @abstractmethod
    def get(self, cited_object: CitedObjectReference) -> bytes:
        """Return verified exact object bytes."""

    @abstractmethod
    def verify(self, cited_object: CitedObjectReference) -> None:
        """Validate object identity, size, and content hash."""

    def get_document(self, cited_object: CitedObjectReference) -> bytes:
        """Read a structural object within the structural document limit."""
        return bounded_document(self.get, cited_object)

    def open(self, cited_object: CitedObjectReference) -> ObjectReader:
        """A reader of the object's bytes.

        The default reads the whole object with `get`; a store that holds
        objects too large for memory streams instead.
        """
        return BytesObjectReader(self.get(cited_object))


@dataclass(frozen=True, slots=True)
class VerifiedObject:
    """One object that a closure walk of this process verified (S7 7.11.5): the exact
    reference, and the stamp of its files taken before it was verified (None: the files
    had no stamp, and the object is never trusted without verifying it again)."""

    reference: CitedObjectReference
    stamp: bytes | None


class VerificationMemo(ABC):
    """An object store that remembers which of its objects this process verified, so that
    a closure walk (`storage.closure.reachable_objects`) verifies only what is new or
    changed.

    The rule that keeps it sound: the stamp of an object's files is taken *before* the
    object is verified, and a remembered object is trusted only while its current stamp
    still equals that one, so a file that changed after it was verified is verified
    again. A store that is no `VerificationMemo` is verified in full every time.
    """

    @abstractmethod
    def closure_stamp(self, cited_object: CitedObjectReference) -> bytes | None:
        """The stamp of the object's files now; None when it has none (never matches)."""

    @abstractmethod
    def trusted(self, cited_object: CitedObjectReference) -> VerifiedObject | None:
        """The remembered verification of exactly this reference, if its files are
        unchanged since; None otherwise (the caller verifies)."""

    @abstractmethod
    def remember(self, verified: Mapping[str, VerifiedObject]) -> None:
        """Remember one completed walk, by content digest."""


class ObjectReader(ABC):
    """Ranged and streaming access to the bytes of one object."""

    @property
    @abstractmethod
    def size(self) -> int:
        """The object's size in bytes."""

    @abstractmethod
    def read(self, offset: int, length: int) -> bytes:
        """Up to `length` bytes from `offset`; fewer only at the end of the object.

        Ranged reads are not verified against the object's digest; a receiver
        verifies what it accepts.
        """

    @abstractmethod
    def chunks(self, size: int = 1024 * 1024) -> Iterator[bytes]:
        """The whole object in order, verified against its digest and size.

        Raises:
            ObjectIntegrityError: after the last chunk, when the bytes read do
                not match the reference.
        """

    def close(self) -> None:
        """Release the reader's files."""

    def __enter__(self) -> ObjectReader:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class BytesObjectReader(ObjectReader):
    """An object reader over bytes already read and verified."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    @property
    def size(self) -> int:
        return len(self._data)

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0:
            raise ValueError("offset and length must not be negative")
        return self._data[offset : offset + length]

    def chunks(self, size: int = 1024 * 1024) -> Iterator[bytes]:
        view = memoryview(self._data)
        for start in range(0, len(view), size):
            yield bytes(view[start : start + size])


def cited_object_document(value: CitedObjectReference) -> dict[str, object]:
    """Canonical portable representation shared by durable record codecs."""
    return {
        "scheme": value.scheme,
        "locator": value.locator,
        "digest": value.digest,
        "media_type": value.media_type,
        "size": value.size,
    }


def digest_journal_payload(payload: FrozenMap) -> Sha256Digest:
    """Compute the stable digest of one full journal payload."""
    return Sha256Digest.from_bytes(canonical_bytes(payload))


def _validate_version(value: int) -> None:
    if type(value) is not int or value < 1:
        raise ContractValidationError("record schema version must be positive")


def _validate_unix_time(value: int) -> None:
    if type(value) is not int or value < 0:
        raise ContractValidationError("Unix timestamp must be nonnegative nanoseconds")


def _validate_name(value: str, label: str) -> None:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(ord(character) < 32 for character in value)
    ):
        raise ContractValidationError(f"{label} must be nonempty portable text")
