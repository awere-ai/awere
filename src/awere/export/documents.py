"""Run export documents: the two record families of a run.

A run export holds a run's metadata records (its run and attempt records) and the
records of every attempt's journal; everything else is an object owned by role.
"""

from __future__ import annotations

from awere.storage.core.codec import metadata_document as metadata_document
from awere.values.storage import JournalRecord


def journal_record_document(record: JournalRecord) -> dict[str, object]:
    return {
        "stream_id": record.stream_id.value,
        "sequence": record.sequence,
        "record_type": record.record_type,
        "record_version": record.record_version,
        "payload_digest": record.payload_digest.value,
        "payload": record.payload,
        "created_at_unix_ns": record.created_at_unix_ns,
    }
