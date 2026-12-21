"""Transactionally mutable local administrative metadata records (S7 7.4.1)."""

from __future__ import annotations

import sqlite3
import time

from awere.storage.core.codec import decode_mapping, encode_mapping
from awere.storage.core.ownership import StoreOwner
from awere.values.common import FrozenMap
from awere.values.errors import (
    RevisionConflictError,
    StorageConflictError,
)
from awere.values.storage import (
    RUN_METADATA_VERSION,
    AttemptId,
    MetadataIdentity,
    MetadataKind,
    MetadataRecord,
    MetadataStore,
    RunId,
)


class LocalMetadataStore(MetadataStore):
    """SQLite administrative records bound to a root or active transaction."""

    def __init__(self, owner: StoreOwner) -> None:
        self._owner = owner

    def create(
        self, kind: MetadataKind, identity: MetadataIdentity, payload: FrozenMap
    ) -> MetadataRecord:
        self._owner.require_open()
        frozen = payload if isinstance(payload, FrozenMap) else FrozenMap(payload)
        now = time.time_ns()
        version = RUN_METADATA_VERSION if kind is MetadataKind.RUN else 1
        return self._insert(
            MetadataRecord(identity, kind, 1, now, now, frozen, version)
        )

    def create_recorded(self, record: MetadataRecord) -> MetadataRecord:
        """Create `record` as it was recorded elsewhere: its revision, its creation
        and update times and its record version are kept (loading a run export,
        S7 7.4.9)."""
        self._owner.require_open()
        if not isinstance(record, MetadataRecord):
            raise TypeError("a recorded metadata record is required")
        return self._insert(record)

    def _insert(self, record: MetadataRecord) -> MetadataRecord:
        kind, identity = record.kind, record.identity
        encoded = encode_mapping(record.payload)

        def insert() -> MetadataRecord:
            try:
                self._owner.sqlite_connection.execute(
                    """
                    INSERT INTO metadata_records
                        (kind, identity, record_version, revision,
                         created_at_unix_ns, updated_at_unix_ns, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        kind.value,
                        identity.value,
                        record.record_version,
                        record.revision,
                        record.created_at_unix_ns,
                        record.updated_at_unix_ns,
                        encoded,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise StorageConflictError(
                    "metadata identity already exists",
                    details={"kind": kind.value, "identity": identity.value},
                ) from error
            return record

        return self._owner.execute_write(insert)

    def get(
        self, kind: MetadataKind, identity: MetadataIdentity
    ) -> MetadataRecord | None:
        self._owner.require_open()
        _validate_kind_identity(kind, identity)
        row = self._owner.sqlite_connection.execute(
            "SELECT * FROM metadata_records WHERE kind = ? AND identity = ?",
            (kind.value, identity.value),
        ).fetchone()
        return _record(row) if row is not None else None

    def list(self, kind: MetadataKind | None = None) -> tuple[MetadataRecord, ...]:
        self._owner.require_open()
        if kind is None:
            rows = self._owner.sqlite_connection.execute(
                "SELECT * FROM metadata_records ORDER BY kind, identity"
            ).fetchall()
        else:
            rows = self._owner.sqlite_connection.execute(
                "SELECT * FROM metadata_records WHERE kind = ? ORDER BY identity",
                (kind.value,),
            ).fetchall()
        return tuple(_record(row) for row in rows)

    def update(
        self,
        kind: MetadataKind,
        identity: MetadataIdentity,
        payload: FrozenMap,
        *,
        expected_revision: int,
    ) -> MetadataRecord:
        self._owner.require_open()
        _validate_kind_identity(kind, identity)
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected metadata revision must be positive")
        frozen = payload if isinstance(payload, FrozenMap) else FrozenMap(payload)
        encoded = encode_mapping(frozen)
        updated = time.time_ns()

        def replace() -> MetadataRecord:
            cursor = self._owner.sqlite_connection.execute(
                """
                UPDATE metadata_records
                SET payload_json = ?, revision = revision + 1,
                    updated_at_unix_ns = ?
                WHERE kind = ? AND identity = ? AND revision = ?
                """,
                (
                    encoded,
                    updated,
                    kind.value,
                    identity.value,
                    expected_revision,
                ),
            )
            if cursor.rowcount != 1:
                raise RevisionConflictError(
                    "metadata expected revision is stale",
                    details={
                        "kind": kind.value,
                        "identity": identity.value,
                        "expected_revision": expected_revision,
                    },
                )
            row = self._owner.sqlite_connection.execute(
                "SELECT * FROM metadata_records WHERE kind = ? AND identity = ?",
                (kind.value, identity.value),
            ).fetchone()
            assert row is not None
            return _record(row)

        return self._owner.execute_write(replace)


def _record(row: sqlite3.Row) -> MetadataRecord:
    kind = MetadataKind(str(row["kind"]))
    identity = _identity(kind, str(row["identity"]))
    return MetadataRecord(
        identity,
        kind,
        int(row["revision"]),
        int(row["created_at_unix_ns"]),
        int(row["updated_at_unix_ns"]),
        decode_mapping(row["payload_json"]),
        int(row["record_version"]),
    )


def _identity(kind: MetadataKind, value: str) -> MetadataIdentity:
    return {MetadataKind.RUN: RunId, MetadataKind.ATTEMPT: AttemptId}[kind](value)


def _validate_kind_identity(kind: MetadataKind, identity: MetadataIdentity) -> None:
    MetadataRecord(identity, kind, 1, 0, 0, FrozenMap())
