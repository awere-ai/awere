"""The chained journal digest of a store, kept in each journal append transaction.

Every journal record's chained digest (S7 section 7.5.1) is stored beside the
journal in the same transaction that appends the record, so that a reader finds
the digest at any position with one B-tree lookup instead of a scan. The chain
covers a record's semantic facts and not its wall-clock time, so a copied journal
keeps its digests.
"""

from __future__ import annotations

import sqlite3
from typing import Protocol

from awere.base.canonical import canonical_bytes
from awere.values.common import Sha256Digest
from awere.values.storage import JournalRecord, JournalStreamId

JOURNAL_CHAIN_VERSION = 1


class IndexOwner(Protocol):
    """The connection that holds the digest table."""

    @property
    def sqlite_connection(self) -> sqlite3.Connection:
        """Connection holding `journal_integrity`."""
        ...


# Chained journal digest ----------------------------------------------------------


def chain_start(stream_id: str) -> Sha256Digest:
    """Chain digest of an empty journal stream."""
    return Sha256Digest.from_bytes(
        canonical_bytes(
            {
                "format": "awere.journal-chain",
                "version": JOURNAL_CHAIN_VERSION,
                "stream_id": stream_id,
            }
        )
    )


def chain_step(prior: str, record: JournalRecord) -> Sha256Digest:
    """Chain digest after one record, given the digest before it.

    A link covers the record's semantic facts: stream, sequence, type, record
    version and payload digest. Wall-clock creation time is not
    covered, so a copied journal keeps its digests.
    """
    return chain_link(
        prior,
        record.stream_id.value,
        record.sequence,
        record.record_type,
        record.record_version,
        record.payload_digest.value,
    )


def chain_link(
    prior: str,
    stream_id: str,
    sequence: int,
    record_type: str,
    record_version: int,
    payload_digest: str,
) -> Sha256Digest:
    """`chain_step` from the header facts alone, without the record's payload."""
    return Sha256Digest.from_bytes(
        canonical_bytes(
            {
                "format": "awere.journal-chain",
                "version": JOURNAL_CHAIN_VERSION,
                "prior": prior,
                "record": {
                    "stream_id": stream_id,
                    "sequence": sequence,
                    "record_type": record_type,
                    "record_version": record_version,
                    "payload_digest": payload_digest,
                },
            }
        )
    )


# Maintenance -------------------------------------------------------------------------


def index_record(owner: IndexOwner, record: JournalRecord) -> None:
    """Chain one record inside the journal append transaction.

    Raises:
        ValueError: The record does not directly follow the chained prefix.
    """
    connection = owner.sqlite_connection
    stream = record.stream_id.value
    last = connection.execute(
        "SELECT sequence, chain_digest FROM journal_integrity WHERE stream_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (stream,),
    ).fetchone()
    if (int(last[0]) if last is not None else 0) != record.sequence - 1:
        raise ValueError("journal integrity has a sequence gap")
    prior = str(last[1]) if last is not None else chain_start(stream).value
    connection.execute(
        "INSERT INTO journal_integrity VALUES (?, ?, ?)",
        (stream, record.sequence, chain_step(prior, record).value),
    )


def indexed_cut(
    owner: IndexOwner, stream: JournalStreamId, sequence: int
) -> Sha256Digest | None:
    """Chain digest of a stream at a journal sequence; ``None`` beyond the chain."""
    if sequence == 0:
        return chain_start(stream.value)
    row = owner.sqlite_connection.execute(
        "SELECT chain_digest FROM journal_integrity WHERE stream_id = ? "
        "AND sequence = ?",
        (stream.value, sequence),
    ).fetchone()
    return Sha256Digest(str(row[0])) if row is not None else None


__all__ = [
    "JOURNAL_CHAIN_VERSION",
    "IndexOwner",
    "chain_link",
    "chain_start",
    "chain_step",
    "index_record",
    "indexed_cut",
]
