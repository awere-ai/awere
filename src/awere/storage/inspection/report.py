"""Read-only audit of a contract 1.0 working store: its records and journal chains (S7
7.4.1, 7.5.1)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import cast

from awere.base.canonical import canonical_bytes
from awere.storage.composition.local import LocalStorage
from awere.storage.repositories.history_index import (
    chain_start,
    chain_step,
    indexed_cut,
)
from awere.values.common import CitedObjectReference, FrozenMap, Sha256Digest
from awere.values.storage import JournalStreamId, MetadataRecord

_PAGE = 512
"""Journal records the audit reads at a time."""


@dataclass(frozen=True, slots=True)
class StorageInspectionReport:
    """The verified records of one local working store.

    Attributes:
        layout_version: The store layout version (`awere.storage` store).
        metadata: The run and attempt records: kind, identity, revision, record
            version and the digest of the payload.
        journals: Each journal stream: identity, kind, record count and the
            chained digest of the whole stream.
    """

    layout_version: int
    metadata: tuple[FrozenMap, ...]
    journals: tuple[FrozenMap, ...]

    def document(self) -> FrozenMap:
        """Canonical report excluding the machine-local storage path."""
        return FrozenMap(
            {
                "layout_version": self.layout_version,
                "metadata": self.metadata,
                "journals": self.journals,
            }
        )


class StorageInspector:
    """Verify a store through its typed views without permitting mutation."""

    def __init__(self, storage: LocalStorage) -> None:
        if not isinstance(storage, LocalStorage):
            raise TypeError("storage inspector requires LocalStorage")
        if not storage.read_only:
            raise ValueError("storage inspector requires a read-only LocalStorage")
        self._storage = storage

    def inspect(self) -> StorageInspectionReport:
        """Verify and summarize the records and journals of the store.

        This is the explicit full audit: it reads every journal record and
        recomputes its chained digest against the stored one, and verifies the
        objects the metadata records cite. Its cost grows with the history.
        """
        return StorageInspectionReport(
            self._storage.layout_version,
            tuple(self._metadata(value) for value in self._storage.metadata.list()),
            tuple(
                self._journal(summary.stream_id)
                for summary in self._storage.journal.list_streams()
            ),
        )

    def _metadata(self, record: MetadataRecord) -> FrozenMap:
        self._verify_cited_objects(record.payload)
        return FrozenMap(
            {
                "kind": record.kind.value,
                "identity": record.identity.value,
                "revision": record.revision,
                "record_version": record.record_version,
                "payload_digest": Sha256Digest.from_bytes(
                    canonical_bytes(record.payload)
                ).value,
            }
        )

    def _journal(self, stream_id: JournalStreamId) -> FrozenMap:
        """Audit one journal by streaming it in pages; summarize, never list it."""
        chain = chain_start(stream_id.value)
        count = 0
        while True:
            page = self._storage.journal.read(
                stream_id, start_sequence=count + 1, stop_sequence=count + _PAGE
            )
            if not page:
                break
            for record in page:
                count += 1
                chain = chain_step(chain.value, record)
                if (
                    record.sequence != count
                    or indexed_cut(self._storage, stream_id, count) != chain
                ):
                    raise ValueError(
                        f"journal {stream_id.value} differs from its chained digest"
                        f" at record {count}"
                    )
        return FrozenMap(
            {
                "stream_id": stream_id.value,
                "record_count": count,
                "journal_digest": chain.value,
            }
        )

    def _verify_cited_objects(self, value: object) -> None:
        if isinstance(value, CitedObjectReference):
            self._storage.objects.verify(value)
        elif isinstance(value, FrozenMap):
            keys = {"scheme", "locator", "digest", "media_type", "size"}
            if set(value) == keys:
                self._storage.objects.verify(
                    CitedObjectReference(
                        cast(str, value["scheme"]),
                        cast(str, value["locator"]),
                        cast(str | None, value["digest"]),
                        cast(str | None, value["media_type"]),
                        cast(int | None, value["size"]),
                    )
                )
                return
            for nested in value.values():
                self._verify_cited_objects(nested)
        elif isinstance(value, tuple):
            for nested in value:
                self._verify_cited_objects(nested)


def inspect_storage(storage_root: Path) -> StorageInspectionReport:
    """Open one query-only database and its objects and audit them."""
    if not isinstance(storage_root, Path):
        raise TypeError("storage inspection root must be pathlib.Path")
    with LocalStorage(storage_root, read_only=True) as storage:
        return StorageInspector(storage).inspect()


__all__ = ["StorageInspectionReport", "StorageInspector", "inspect_storage"]
