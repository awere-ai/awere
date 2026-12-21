"""Retain live fold drains in bounded tests without applying history records."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import fields, replace
from unittest.mock import patch

from awere.attempt.controller import RunController
from awere.attempt.fold import Fold
from awere.attempt.records import CALL, CHECKPOINT_PUBLISHED, Record
from awere.schedule.records import EndRecord, Journal, Trajectory


def join(*contributions: Journal) -> Journal:
    result = Journal()
    for journal in contributions:
        for field in fields(Journal):
            if field.name != "late_deliveries":
                getattr(result, field.name).extend(getattr(journal, field.name))
        indices = {output.key(): i for i, output in enumerate(result.outputs)}
        for key, identifier in journal.late_deliveries:
            if key not in indices:
                raise AssertionError(f"late delivery has no live output: {key}")
            index = indices[key]
            output = result.outputs[index]
            result.outputs[index] = replace(
                output, deliveries=(*output.deliveries, identifier)
            )
    return result


class LiveJournal:
    def __init__(self) -> None:
        self.journals: dict[str, Journal] = {}
        self.cuts: dict[tuple[str, int], Journal] = {}
        self.dispatch: list[dict[str, object]] = []

    def capture(
        self, attempt: str, sequence: int, fold: Fold, records: Sequence[Record]
    ) -> None:
        drained, late = fold.drain_kept()
        drained.late_deliveries.extend(late)
        journal = join(self.journals.get(attempt, Journal()), drained)
        journal.batches = [
            b for b in journal.batches if b.execution not in fold.left_out
        ]
        self.journals[attempt] = journal
        for record in records:
            if record.record_type == CALL:
                self.dispatch.append(deepcopy(dict(record.payload)))
            if record.record_type == CHECKPOINT_PUBLISHED:
                self.cuts[attempt, sequence] = deepcopy(journal)

    def trajectory(self, attempt: str, end: EndRecord | None) -> Trajectory:
        return Trajectory.of(self.journals[attempt], end)

    def cut_documents(self) -> list[dict[str, object]]:
        return [
            {
                "attempt": attempt,
                "sequence": sequence,
                "digest": Trajectory.of(journal, None).digest(),
            }
            for (attempt, sequence), journal in self.cuts.items()
        ]

    @contextmanager
    def install(self) -> Iterator[LiveJournal]:
        """Enable retention before the first live operation, then observe journals.

        Rebuild/replay folds may also retain locally, but only controller folds
        contribute. No record is applied by this adapter. Patches always unwind.
        """
        initialize = Fold.__init__
        journal = RunController._journal

        def kept(fold, *args, **kwargs):
            kwargs["keep"] = True
            initialize(fold, *args, **kwargs)

        def append(controller, records):
            sequence = journal(controller, records)
            if controller.fold is not None:
                self.capture(controller.attempt_id, sequence, controller.fold, records)
            return sequence

        with (
            patch.object(Fold, "__init__", kept),
            patch.object(RunController, "_journal", append),
        ):
            yield self
