"""Reading a 4.0 run back from an archive, as a `HistorySource`."""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping
from typing import cast

from awere.attempt.records import Record
from awere.attempt.store import stream_of, thaw
from awere.base.canonical import JsonValue
from awere.evidence import EvidenceKind, EvidenceReader
from awere.runs.objects import ExportObjects
from awere.values.common import CitedObjectReference

MAX_BYTES = 64 * 1024 * 1024


class ExportSource:
    """The attempts, journals and documents of one run in an opened archive."""

    def __init__(self, evidence: EvidenceReader, run_id: str) -> None:
        self.evidence = evidence
        self.objects = ExportObjects(evidence)
        self.run_id = run_id

    def attempts(self) -> list[tuple[str, dict[str, object]]]:
        found: list[tuple[str, dict[str, object]]] = []
        for record in self.evidence.records(kind=EvidenceKind.METADATA):
            document = cast(Mapping[str, object], thaw(record.document))
            if document["kind"] == "attempt":
                payload = cast(dict[str, object], document["payload"])
                found.append((cast(str, document["identity"]), payload))
        return sorted(found, key=lambda item: cast(int, item[1]["number"]))

    def iterate(
        self,
        attempt_id: str,
        start: int = 1,
        only: Collection[str] | None = None,
    ) -> Iterator[tuple[int, Record]]:
        for row in self.evidence.records(
            kind=EvidenceKind.JOURNAL_RECORD,
            stream_id=stream_of(attempt_id).value,
        ):
            document = cast(Mapping[str, object], thaw(row.document))
            sequence = cast(int, document["sequence"])
            kind = cast(str, document["record_type"])
            if sequence < start or (only is not None and kind not in only):
                continue
            payload = cast(Mapping[str, object], document["payload"])
            yield sequence, Record(kind, payload)

    def read(self, attempt_id: str, start: int = 1) -> list[tuple[int, Record]]:
        return list(self.iterate(attempt_id, start))

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue:
        return thaw(
            self.evidence.read_cited_document(cited_object, max_bytes=MAX_BYTES)
        )
