"""The journal record of a run, as the value that `RunHistory.records` returns (S7 7.5)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from awere.attempt import records as attempt_records
from awere.attempt.records import RecordKind
from awere.base.canonical import JsonValue


@dataclass(frozen=True, slots=True)
class Record:
    """One journal record as a run reader returns it: its type and its payload as a
    JSON value (the journal's own record is `awere.attempt.records.Record`)."""

    record_type: str
    payload: Mapping[str, JsonValue]

    @property
    def kind(self) -> RecordKind:
        """How `apply` treats the record: causal, consequence, control or evidence."""
        return attempt_records.record_type(self.record_type).kind


def record_of(record: attempt_records.Record) -> Record:
    """The value of a journal record."""
    return Record(record.record_type, cast(Mapping[str, JsonValue], record.payload))
