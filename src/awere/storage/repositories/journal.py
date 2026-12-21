"""Transactional append-only local journal streams (S7 7.5.1, 7.7)."""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import NamedTuple

from awere.base.digest import sha256_text
from awere.storage.core.codec import decode_mapping, decode_object, encode_mapping
from awere.storage.core.ownership import StoreOwner
from awere.values.common import FrozenMap, Sha256Digest
from awere.values.errors import ContractValidationError, StorageConflictError
from awere.values.storage import (
    JournalRecord,
    JournalStore,
    JournalStreamId,
    JournalStreamSummary,
    digest_journal_payload,
)


class StoredRecord(NamedTuple):
    """One journal record as stored, its payload bytes verified and not yet decoded."""

    sequence: int
    record_type: str
    record_version: int
    payload_json: bytes

    def payload(self) -> dict[str, object]:
        """The payload as plain JSON values, a new one at each call. Refuses bytes
        that are not canonical; `FrozenMap` would check nothing more."""
        return decode_object(self.payload_json)


class LocalJournalStore(JournalStore):
    """Authoritative per-stream sequences bound to one SQLite transaction policy."""

    def __init__(self, owner: StoreOwner) -> None:
        self._owner = owner
        self._decoded: OrderedDict[
            tuple[str, int], tuple[sqlite3.Row, JournalRecord, int]
        ] = OrderedDict()
        self._decoded_bytes = 0

    def append(
        self,
        stream_id: JournalStreamId,
        record_type: str,
        payload: FrozenMap,
        *,
        record_version: int = 1,
    ) -> JournalRecord:
        self._owner.require_open()
        if not isinstance(payload, FrozenMap):
            raise TypeError("journal payload must be a FrozenMap")
        payload_digest = digest_journal_payload(payload)
        return self._insert(
            stream_id,
            lambda sequence: JournalRecord(
                stream_id,
                sequence,
                record_type,
                payload,
                payload_digest,
                time.time_ns(),
                record_version,
            ),
        )

    def append_recorded(self, record: JournalRecord) -> JournalRecord:
        """Append `record` as it was recorded elsewhere, with its creation time; its
        sequence must be the stream's next one (loading a run export, S7 7.4.9).

        Raises:
            StorageConflictError: the sequence is not the next one of the stream.
        """
        self._owner.require_open()
        if not isinstance(record, JournalRecord):
            raise TypeError("a recorded journal record is required")

        def recorded(sequence: int) -> JournalRecord:
            if sequence != record.sequence:
                raise StorageConflictError(
                    "a recorded journal record is not the next of its stream",
                    details={"expected": sequence, "found": record.sequence},
                )
            return record

        return self._insert(record.stream_id, recorded)

    def _insert(
        self, stream_id: JournalStreamId, build: Callable[[int], JournalRecord]
    ) -> JournalRecord:
        """Insert the record that `build` makes for the stream's next sequence,
        which is read inside the write."""

        def insert() -> JournalRecord:
            row = self._owner.sqlite_connection.execute(
                """
                SELECT COALESCE(MAX(sequence), 0) + 1 AS next_sequence
                FROM journal_records WHERE stream_id = ?
                """,
                (stream_id.value,),
            ).fetchone()
            assert row is not None
            record = build(int(row["next_sequence"]))
            try:
                self._owner.sqlite_connection.execute(
                    """
                    INSERT INTO journal_records
                        (stream_id, sequence, record_type, record_version,
                         payload_json, payload_digest, created_at_unix_ns)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.stream_id.value,
                        record.sequence,
                        record.record_type,
                        record.record_version,
                        encode_mapping(record.payload),
                        record.payload_digest.value,
                        record.created_at_unix_ns,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise StorageConflictError(
                    "journal sequence or record violates durable constraints"
                ) from error
            self._owner.journal_appended(record)
            return record

        return self._owner.execute_write(insert)

    def read(
        self,
        stream_id: JournalStreamId,
        *,
        start_sequence: int = 1,
        stop_sequence: int | None = None,
    ) -> tuple[JournalRecord, ...]:
        self._owner.require_open()
        started = time.monotonic_ns()
        _check_range(start_sequence, stop_sequence)
        if stop_sequence is None:
            rows = self._owner.sqlite_connection.execute(
                """
                SELECT * FROM journal_records
                WHERE stream_id = ? AND sequence >= ?
                ORDER BY sequence
                """,
                (stream_id.value, start_sequence),
            ).fetchall()
        else:
            rows = self._owner.sqlite_connection.execute(
                """
                SELECT * FROM journal_records
                WHERE stream_id = ? AND sequence >= ? AND sequence <= ?
                ORDER BY sequence
                """,
                (stream_id.value, start_sequence, stop_sequence),
            ).fetchall()
        records = tuple(self._decode_record(row) for row in rows)
        self._owner.observe("journal_read", time.monotonic_ns() - started)
        return records

    def stored(
        self, stream_id: JournalStreamId, *, start_sequence: int, stop_sequence: int
    ) -> list[StoredRecord]:
        """A sequence range in ascending order, undecoded: what a reader that uses
        few of the records, or wants plain values, reads instead of `read`.

        The digest is the one of the stored bytes, so every record is verified
        (S7 7.5.1) at the cost of hashing it, and a caller decodes only those it uses.

        Raises:
            ContractValidationError: a record differs from its digest.
            ValueError: the range is not one that `read` takes.
        """
        self._owner.require_open()
        started = time.monotonic_ns()
        _check_range(start_sequence, stop_sequence)
        records: list[StoredRecord] = []
        for (
            sequence,
            kind,
            version,
            data,
            digest,
        ) in self._owner.sqlite_connection.execute(
            """
                SELECT sequence, record_type, record_version, payload_json,
                       payload_digest
                FROM journal_records
                WHERE stream_id = ? AND sequence >= ? AND sequence <= ?
                ORDER BY sequence
                """,
            (stream_id.value, start_sequence, stop_sequence),
        ):
            if sha256_text(data) != digest:
                raise ContractValidationError("journal payload digest differs")
            records.append(StoredRecord(sequence, kind, version, data))
        self._owner.observe("journal_read", time.monotonic_ns() - started)
        return records

    def _decode_record(self, row: sqlite3.Row) -> JournalRecord:
        # Reuse validation only for an exact, freshly read row. Identity or digest
        # alone cannot detect database corruption or a rolled-back replacement.
        key = (str(row["stream_id"]), int(row["sequence"]))
        cached = self._decoded.get(key)
        if cached is not None:
            if cached[0] == row:
                self._decoded.move_to_end(key)
                return cached[1]
            self._decoded_bytes -= self._decoded.pop(key)[2]
        record = _record(row)
        # Bound both entry count and retained source size, including unusually
        # large metadata strings.
        size = sum(
            len(value) if isinstance(value, bytes) else len(value) * 4
            for value in row
            if isinstance(value, (str, bytes))
        )
        if size <= 4 * 1024 * 1024:
            while self._decoded and (
                len(self._decoded) >= 1024
                or self._decoded_bytes + size > 4 * 1024 * 1024
            ):
                self._decoded_bytes -= self._decoded.popitem(last=False)[1][2]
            self._decoded[key] = (row, record, size)
            self._decoded_bytes += size
        return record

    def clear_cache(self) -> None:
        self._decoded.clear()
        self._decoded_bytes = 0

    def latest(
        self,
        stream_id: JournalStreamId,
        *,
        record_types: tuple[str, ...] = (),
    ) -> JournalRecord | None:
        """Read the latest matching record without scanning older payloads."""
        self._owner.require_open()
        kinds = tuple(record_types)
        if any(not isinstance(value, str) or not value for value in kinds):
            raise ValueError("journal record types must be nonempty text")
        if len(set(kinds)) != len(kinds):
            raise ValueError("journal record types must be unique")
        parameters: tuple[object, ...] = (stream_id.value,)
        predicate = ""
        if kinds:
            predicate = " AND record_type IN (" + ",".join("?" for _ in kinds) + ")"
            parameters = (*parameters, *kinds)
        row = self._owner.sqlite_connection.execute(
            "SELECT * FROM journal_records WHERE stream_id = ?"
            + predicate
            + " ORDER BY sequence DESC LIMIT 1",
            parameters,
        ).fetchone()
        if row is None:
            return None
        return self._decode_record(row)

    def list_streams(self) -> tuple[JournalStreamSummary, ...]:
        """List nonempty streams and verify their contiguous current cuts."""
        self._owner.require_open()
        rows = self._owner.sqlite_connection.execute(
            """
            SELECT stream_id, COUNT(*) AS record_count,
                   MAX(sequence) AS last_sequence
            FROM journal_records
            GROUP BY stream_id
            ORDER BY stream_id
            """
        ).fetchall()
        return tuple(
            JournalStreamSummary(
                JournalStreamId(str(row["stream_id"])),
                int(row["record_count"]),
                int(row["last_sequence"]),
            )
            for row in rows
        )

    def records_of_type(self, record_type: str) -> tuple[JournalRecord, ...]:
        """Every record of one type, of every stream, in stream and sequence order."""
        self._owner.require_open()
        rows = self._owner.sqlite_connection.execute(
            """
            SELECT * FROM journal_records WHERE record_type = ?
            ORDER BY stream_id, sequence
            """,
            (record_type,),
        ).fetchall()
        return tuple(self._decode_record(row) for row in rows)

    def record_types(self) -> frozenset[str]:
        """Every record type the store's journals hold, without decoding payloads."""
        self._owner.require_open()
        return frozenset(
            str(row[0])
            for row in self._owner.sqlite_connection.execute(
                "SELECT DISTINCT record_type FROM journal_records"
            )
        )


def _check_range(start_sequence: int, stop_sequence: int | None) -> None:
    if type(start_sequence) is not int or start_sequence < 1:
        raise ValueError("journal start sequence must be positive")
    if stop_sequence is not None and (
        type(stop_sequence) is not int or stop_sequence < start_sequence
    ):
        raise ValueError("journal stop sequence must not precede start")


def _record(row: sqlite3.Row) -> JournalRecord:
    """A stored row as a record. The digest is checked over the stored bytes, which
    `decode_mapping` requires to be canonical, so the frozen payload need not be
    serialized and hashed again."""
    data = bytes(row["payload_json"])
    payload = decode_mapping(data)
    digest = str(row["payload_digest"])
    if sha256_text(data) != digest:
        raise ContractValidationError("journal payload digest differs")
    return JournalRecord.from_stored(
        JournalStreamId(str(row["stream_id"])),
        int(row["sequence"]),
        str(row["record_type"]),
        payload,
        Sha256Digest(digest),
        int(row["created_at_unix_ns"]),
        int(row["record_version"]),
    )
