"""Persistence of runs in a local working store (S7 7.3, 7.5, 7.7).

A working store holds one run: one run record (metadata kind `run`) with its lock,
tags and origin, one attempt record per attempt (`RUN:attempt-N`) with the
attempt's lock, start, source modes and engineering settings, and one journal
stream per attempt (`journal:RUN:attempt-N`). Objects (locks, framework states,
checkpoint documents, component snapshots) are in the store's object store.

Records of one operation (a causal record and its consequences) are appended in
one transaction. The durability mode of the lock applies (S7 7.7); failure,
hold, stop, checkpoint publication and attempt-end records are flushed at once.

An attempt holds an exclusive claim on the store (an advisory file lock) while
it runs, so that a restore is refused while an earlier attempt still runs (S7
7.3.4). A crash releases the claim.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from awere.attempt.inputs import (
    AUTHORED_INPUT_LIMIT as AUTHORED_INPUT_LIMIT,
)
from awere.attempt.inputs import AuthoredInput as AuthoredInput
from awere.attempt.inputs import InputKind as InputKind
from awere.attempt.inputs import _input_too_large
from awere.attempt.payloads import check_payload
from awere.attempt.records import (
    CHECKPOINT_PUBLISHED,
    Record,
    RecordError,
    record_type,
    written_version,
)
from awere.base.canonical import (
    JsonValue,
    canonical_bytes,
    require_canonical_json,
)
from awere.base.experiment_layout import CLAIM_FILE
from awere.base.launch.containment import DEBUG_MODE_TAG
from awere.base.limits import EXPORT_STRUCTURAL_LIMIT
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.versions import find_version_error, version_error, version_fix
from awere.framework_digest import framework_digest
from awere.storage import LocalStorage
from awere.storage.core.codec import metadata_document, parse_cited_object
from awere.storage.objects.store import OBJECT_SCHEME
from awere.storage.record_roles import (
    require_version,
)
from awere.storage.repositories.journal import LocalJournalStore, StoredRecord
from awere.values.common import (
    CitedObjectReference,
    FrozenMap,
    Sha256Digest,
    freeze_portable,
)
from awere.values.errors import (
    StorageConflictError,
    StorageRecoveryRequiredError,
    StoreLayoutError,
)
from awere.values.recording import ConsistentPrefix
from awere.values.storage import (
    RUN_METADATA_VERSION,
    AttemptId,
    JournalRecord,
    JournalStreamId,
    MetadataKind,
    MetadataRecord,
    ObjectStore,
    RunId,
    cited_object_document,
)
from awere.version import __version__

LOCK_MEDIA = "application/vnd.awere.lock+json"
STATE_MEDIA = "application/vnd.awere.framework-state+json"
CHECKPOINT_MEDIA = "application/vnd.awere.checkpoint+json"
EVIDENCE_MEDIA = "application/vnd.awere.evidence+json"
LOG_MEDIA = "application/vnd.awere.host-log+json"
"""An evidence record's document: the record as the component wrote it."""
CONTRACT = "1.0"
"""The `contract` field of a 1.0 run record."""
JOURNAL_PAGE = 2_000
"""Records that `RunStore.iterate` reads from the journal at a time."""


def _attempt_document(
    run_id: str,
    number: int,
    payload: Mapping[str, object],
    authored_input: AuthoredInput | None,
) -> tuple[AttemptId, FrozenMap]:
    identity = AttemptId(f"{run_id}:attempt-{number}")
    document = {
        **payload,
        "run_id": run_id,
        "number": number,
        "journal_stream_id": stream_of(identity.value).value,
        "input": None if authored_input is None else authored_input.document(),
    }
    return identity, _frozen(document)


def preview_json(document: object, media_type: str) -> CitedObjectReference:
    """The reference a working store will give canonical JSON without writing it."""
    data = canonical_bytes(document)
    digest = Sha256Digest.from_bytes(data).value
    return CitedObjectReference(OBJECT_SCHEME, digest, digest, media_type, len(data))


def check_attempt_input(
    run_id: str,
    number: int,
    payload: Mapping[str, object],
    authored_input: AuthoredInput,
) -> None:
    """Check the export line before publishing the input or the attempt."""
    authored_input.check_size()
    identity, document = _attempt_document(run_id, number, payload, authored_input)
    # Bound the integer fields of the JSONL envelope by their SQLite widths.
    maximum = (1 << 63) - 1
    envelope = MetadataRecord(
        identity, MetadataKind.ATTEMPT, maximum, maximum, maximum, FrozenMap()
    )
    envelope_size = len(canonical_bytes(metadata_document(envelope))) - 2
    if len(canonical_bytes(document)) + envelope_size + 1 > EXPORT_STRUCTURAL_LIMIT:
        _input_too_large(authored_input.source, "64 MiB attempt metadata line limit")


def older_store_refusal(error: StoreLayoutError, stopped: str) -> Refused | None:
    """The validity refusal for an unsupported or invalid working store."""
    version = find_version_error(error)
    if version is None:
        return Refused(
            Refusal(
                "store_invalid",
                stopped,
                str(error),
                "make the run again with this release, or export it with the build "
                "that wrote it",
                RefusalClass.VALIDITY,
            )
        )
    return Refused(
        Refusal(
            "version_unsupported",
            stopped,
            str(version),
            version_fix("awere.store-layout"),
            RefusalClass.VALIDITY,
        )
    )


class StoreBusy(RuntimeError):
    """Another attempt of the run holds the store (S7 7.3.4)."""


def thaw(value: object) -> JsonValue:
    """A frozen portable value as plain dicts and lists."""
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(item) for item in value]
    return cast(JsonValue, value)


def stream_of(attempt_id: str) -> JournalStreamId:
    return JournalStreamId(f"journal:{attempt_id}")


class RunStore:
    """One 1.0 run in one local working store."""

    def __init__(self, root: Path, *, read_only: bool = False) -> None:
        self.root = root
        try:
            self.storage = LocalStorage(root, read_only=read_only)
        except StoreLayoutError as error:
            refusal = older_store_refusal(error, f"opening the working store {root}")
            if refusal is not None:
                raise refusal from error
            raise
        except StorageRecoveryRequiredError as error:
            raise Refused(
                Refusal(
                    "store_needs_recovery",
                    str(error.details["stopped"]),
                    str(error.details["why"]),
                    str(error.details["fix"]),
                    RefusalClass.ENGINEERING,
                )
            ) from error
        self._claim: int | None = None

    def close(self) -> None:
        self.release()
        self.storage.close()

    def __enter__(self) -> RunStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # Claim ----------------------------------------------------------------------

    def claim(self) -> None:
        """Take the exclusive attempt claim.

        Raises:
            StoreBusy: another attempt of the run is still running.
        """
        if self._claim is not None:
            return
        descriptor = os.open(self.root / CLAIM_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            raise StoreBusy("an earlier attempt of this run is still running") from None
        self._claim = descriptor

    def check_claim(self) -> None:
        """Check for a running attempt without opening a file for writing."""
        if self.claimed:
            return
        try:
            descriptor = os.open(self.root / CLAIM_FILE, os.O_RDONLY)
        except FileNotFoundError:
            return
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StoreBusy("an earlier attempt of this run is still running") from None
        finally:
            os.close(descriptor)

    def release(self) -> None:
        if self._claim is not None:
            fcntl.flock(self._claim, fcntl.LOCK_UN)
            os.close(self._claim)
            self._claim = None

    @property
    def claimed(self) -> bool:
        return self._claim is not None

    # Durability -----------------------------------------------------------------

    def configure_durability(
        self, mode: str, *, max_commits: int = 64, max_delay: float = 1.0
    ) -> None:
        """`consistent_prefix` (default window 64 commits or 1 s) or `strict`."""
        if mode == "strict":
            self.storage.configure_durability("strict")
        else:
            self.storage.configure_durability(ConsistentPrefix(max_commits, max_delay))

    # Objects --------------------------------------------------------------------

    @property
    def objects(self) -> ObjectStore:
        return self.storage.objects

    def put_json(self, document: object, media_type: str) -> CitedObjectReference:
        return self.storage.objects.put(
            canonical_bytes(document), media_type=media_type
        )

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue:
        return thaw(
            require_canonical_json(self.storage.objects.get_document(cited_object))
        )

    # Run and attempt records --------------------------------------------------

    def create_run(
        self,
        run_id: str,
        lock_document: Mapping[str, object] | CitedObjectReference,
        *,
        origin: Mapping[str, object] | None = None,
        tags: Sequence[str] = (),
        containment_tags: Sequence[str] = (DEBUG_MODE_TAG,),
        protect_data: bool = False,
        rerun_of: Mapping[str, object] | None = None,
    ) -> CitedObjectReference:
        """Create the run record; return the stored lock.

        `protect_data` is the recorded protection for the run (S7 7.4.4).
        `rerun_of` names the run whose
        lock a rerun planned again, `{run_id, lock_digest}` (S7 7.3.2); the origin
        stays derive-only, and lineage does not follow reruns.
        """
        if type(protect_data) is not bool:
            raise TypeError("run protection must be Boolean")
        if self.storage.metadata.list(MetadataKind.RUN):
            # Two starts may pass the directory check together; the claim orders them.
            raise Refused(
                Refusal(
                    "run_exists",
                    f"creating run {run_id} in {self.root}",
                    "the store already holds a run, and a store holds one run",
                    "choose a new directory, or `restore` or `derive` from this one",
                    RefusalClass.ENGINEERING,
                )
            )
        lock = (
            lock_document
            if isinstance(lock_document, CitedObjectReference)
            else self.put_json(lock_document, LOCK_MEDIA)
        )
        payload = {
            "contract": CONTRACT,
            "framework_version": __version__,
            "framework_digest": framework_digest(),
            "lock": _cited_object_document(lock),
            "tags": [*containment_tags, *tags],
            "credential_recipients": [],
            "notices": [],
            "origin": None if origin is None else dict(origin),
            "protect_data": protect_data,
            "rerun_of": None if rerun_of is None else dict(rerun_of),
            "retried_executions": 0,
        }
        self.storage.metadata.create(MetadataKind.RUN, RunId(run_id), _frozen(payload))
        return lock

    def run(self) -> tuple[str, dict[str, object]]:
        record = self._run_record()
        return record.identity.value, cast(dict[str, object], thaw(record.payload))

    def _run_record(self) -> MetadataRecord:
        records = self.storage.metadata.list(MetadataKind.RUN)
        if len(records) != 1:
            raise StorageConflictError("a 1.0 working store holds exactly one run")
        record = records[0]
        if record.record_version != RUN_METADATA_VERSION:
            raise version_error(
                "awere.run-metadata", record.record_version, StorageConflictError
            )
        if type(record.payload.get("protect_data")) is not bool:
            raise StorageConflictError(
                "run record protect_data is missing or is not Boolean"
            )
        return record

    def created(self) -> int:
        """When the run record was created, in ns since the epoch."""
        (record,) = self.storage.metadata.list(MetadataKind.RUN)
        return record.created_at_unix_ns

    def update_run(self, changes: Mapping[str, object]) -> None:
        record = self._run_record()
        payload = cast(dict[str, object], thaw(record.payload))
        if "protect_data" in changes and (
            type(changes["protect_data"]) is not bool
            or (payload["protect_data"] is True and changes["protect_data"] is False)
        ):
            raise StorageConflictError("run protection can only be strengthened")
        payload.update(changes)
        self.storage.metadata.update(
            MetadataKind.RUN,
            record.identity,
            _frozen(payload),
            expected_revision=record.revision,
        )

    def attempts(self) -> list[tuple[str, dict[str, object]]]:
        """Every attempt record, in attempt order."""
        found = [
            (record.identity.value, cast(dict[str, object], thaw(record.payload)))
            for record in self.storage.metadata.list(MetadataKind.ATTEMPT)
        ]
        return sorted(found, key=lambda item: cast(int, item[1]["number"]))

    def attempt(self, attempt_id: str) -> dict[str, object]:
        record = self.storage.metadata.get(MetadataKind.ATTEMPT, AttemptId(attempt_id))
        if record is None:
            raise KeyError(attempt_id)
        return cast(dict[str, object], thaw(record.payload))

    def new_attempt(
        self,
        payload: Mapping[str, object],
        *,
        authored_input: AuthoredInput | None = None,
        before_record: Callable[[], None] | None = None,
    ) -> str:
        """Create the next attempt record `RUN:attempt-N`; return its id."""
        run_id, _ = self.run()
        number = len(self.attempts()) + 1
        if authored_input is not None:
            check_attempt_input(run_id, number, payload, authored_input)
        identity, frozen = _attempt_document(run_id, number, payload, authored_input)
        if before_record is not None:
            before_record()
        self.storage.metadata.create(MetadataKind.ATTEMPT, identity, frozen)
        return identity.value

    def update_attempt(self, attempt_id: str, changes: Mapping[str, object]) -> None:
        record = self.storage.metadata.get(MetadataKind.ATTEMPT, AttemptId(attempt_id))
        assert record is not None
        payload = cast(dict[str, object], thaw(record.payload))
        payload.update(changes)
        self.storage.metadata.update(
            MetadataKind.ATTEMPT,
            AttemptId(attempt_id),
            _frozen(payload),
            expected_revision=record.revision,
        )

    # Journal --------------------------------------------------------------------

    def append(self, attempt_id: str, records: Sequence[Record]) -> int:
        """Append records of one operation atomically; return the last sequence."""
        if not records:
            return self.last_sequence(attempt_id)
        stream = stream_of(attempt_id)
        last = 0
        durable = any(record.record_type == CHECKPOINT_PUBLISHED for record in records)
        with self.storage.transaction(durable=durable) as transaction:
            for record in records:
                appended = transaction.journal.append(
                    stream,
                    record.record_type,
                    _frozen(dict(record.payload)),
                    record_version=written_version(record),
                )
                last = appended.sequence
        return last

    def create_recorded(self, record: MetadataRecord) -> None:
        """Create a run or attempt record as it was recorded (loading a run export)."""
        self.storage.metadata.create_recorded(record)

    def append_recorded(self, records: Sequence[JournalRecord]) -> None:
        """Append journal records as they were recorded, sequences and times
        included, in one transaction (loading a run export)."""
        durable = any(record.record_type == CHECKPOINT_PUBLISHED for record in records)
        with self.storage.transaction(durable=durable) as transaction:
            journal = cast(LocalJournalStore, transaction.journal)
            for record in records:
                journal.append_recorded(record)

    def read(self, attempt_id: str, start: int = 1) -> list[tuple[int, Record]]:
        """The records of an attempt from `start`, with their sequences."""
        return list(self.iterate(attempt_id, start))

    def iterate(
        self,
        attempt_id: str,
        start: int = 1,
        only: Collection[str] | None = None,
    ) -> Iterator[tuple[int, Record]]:
        """The records of an attempt from `start` to its last at the time of the call,
        read from the store in pages of `JOURNAL_PAGE`, so that memory does not grow
        with the length of the journal.

        `only` keeps the records of these types and decodes no other, which is most of
        the cost of a long journal. The others are verified all the same (`_verified`).
        """
        for stored in self._verified(attempt_id, start):
            if only is None or stored.record_type in only:
                payload = stored.payload()
                check_payload(stored.record_type, stored.record_version, payload)
                yield stored.sequence, Record(stored.record_type, payload)

    def count(self, attempt_id: str, kind: str, start: int = 1) -> int:
        """The records of type `kind` from `start`, verified and not decoded."""
        return sum(
            1
            for stored in self._verified(attempt_id, start)
            if stored.record_type == kind
        )

    def _verified(self, attempt_id: str, start: int) -> Iterator[StoredRecord]:
        """Every record from `start`, each with a known type, a version its type reads
        and the bytes of its digest."""
        stream = stream_of(attempt_id)
        last = self.last_sequence(attempt_id)
        for first in range(start, last + 1, JOURNAL_PAGE):
            for stored in self.storage.journal.stored(
                stream,
                start_sequence=first,
                stop_sequence=min(first + JOURNAL_PAGE - 1, last),
            ):
                record_type(stored.record_type)
                require_version(stored.record_type, stored.record_version, RecordError)
                yield stored

    def last_sequence(self, attempt_id: str) -> int:
        stream = stream_of(attempt_id)
        for summary in self.storage.journal.list_streams():
            if summary.stream_id == stream:
                return summary.last_sequence
        return 0


def _frozen(value: object) -> FrozenMap:
    return cast(FrozenMap, freeze_portable(value))


def _cited_object_document(cited_object: CitedObjectReference) -> dict[str, object]:
    return cast(dict[str, object], thaw(cited_object_document(cited_object)))


def cited_object_from(value: object) -> CitedObjectReference:
    """An object reference from its stored document."""
    return parse_cited_object(thaw(value))


def cited_object_doc(cited_object: CitedObjectReference) -> dict[str, object]:
    return _cited_object_document(cited_object)


@contextmanager
def opened(root: Path, *, read_only: bool = False) -> Iterator[RunStore]:
    store = RunStore(root, read_only=read_only)
    try:
        yield store
    finally:
        store.close()
