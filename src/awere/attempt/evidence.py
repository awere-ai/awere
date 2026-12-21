"""Read evidence from a run journal."""

from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import Protocol, cast

from awere.attempt.records import CALL, EVIDENCE, Record, base_execution, unpos
from awere.attempt.store import cited_object_from
from awere.base.canonical import JsonValue
from awere.values.common import CitedObjectReference


@dataclass(frozen=True)
class EvidenceItem:
    """A component's evidence record as the run's journal holds it (S7 7.5.1)."""

    instance: str
    execution: str
    sequence: int
    record: JsonValue
    tag: str | None
    attempt: str
    t: int = 0
    """The call's batch time, or its starting time for an eager call, in ticks."""


class EvidenceSource(Protocol):
    """Where a run's attempts, journals and documents are read from: a working
    store, or one run of a run export."""

    def attempts(self) -> list[tuple[str, dict[str, object]]]: ...

    def iterate(
        self,
        attempt_id: str,
        start: int = 1,
        only: Collection[str] | None = None,
    ) -> Iterator[tuple[int, Record]]: ...

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue: ...


def iter_evidence(store: EvidenceSource) -> Iterator[EvidenceItem]:
    """Every evidence record of a run's attempts, in journal order, one at a time."""
    times: dict[str, int] = {}
    for attempt_id, _ in store.attempts():
        for _, record in store.iterate(attempt_id, only=(EVIDENCE, CALL)):
            payload = record.payload
            execution = cast(str, payload["execution"])
            if record.record_type == CALL:
                batch = unpos(payload["batch"])
                times[execution] = (
                    cast(int, payload["t"]) if batch is None else batch.t_ticks
                )
                continue
            # Retries name the original call. Catch-up can reuse a call from an
            # earlier attempt, so its timestamp is still in the index.
            t = times.get(base_execution(execution), 0) if execution is not None else 0
            yield EvidenceItem(
                instance=cast(str, payload["instance"]),
                execution=execution,
                sequence=cast(int, payload["sequence"]),
                record=store.get_json(cited_object_from(payload["record"])),
                tag=cast(str | None, payload["tag"]),
                attempt=attempt_id,
                t=t,
            )


def read_evidence(store: EvidenceSource) -> list[EvidenceItem]:
    """Every evidence record of a run's attempts, in journal order."""
    return list(iter_evidence(store))
