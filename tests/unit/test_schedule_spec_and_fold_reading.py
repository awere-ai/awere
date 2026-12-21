"""Replay refuses what a scheduler that respects safe time cannot write, and reads
the scheduling spec and initialization strictly (S7 7.8.4 item 6, S7B 7B.5, 7B.8)."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from awere.attempt.fold import Fold
from awere.attempt.history import _started
from awere.attempt.lockspec import check_spec_lock
from awere.attempt.records import RecordError
from awere.attempt.specdoc import spec_document, spec_from_document
from awere.lock.lock import Lock
from awere.schedule.engine import Scheduler
from awere.schedule.model import ReturnViolation, TimerSet, ViolationKind
from tests.support.fold_vectors import _busy_placement
from tests.support.lock_vectors import PATH

LOCK_VECTOR = next(
    case["expected"]
    for case in json.loads(PATH.read_text(encoding="utf-8"))["cases"]
    if case["name"] == "dynamic-group-port-kinds-and-timing"
)
SPEC: dict[str, Any] = LOCK_VECTOR["schedule_spec"]


def test_the_spec_reader_reads_a_written_spec_back() -> None:
    assert spec_document(spec_from_document(SPEC)) == SPEC


def test_the_spec_must_be_the_function_of_its_lock() -> None:
    """The schedule spec must be derived from its lock (S7B 7B.8.1, S7 7.8.4)."""
    lock = Lock.from_document(LOCK_VECTOR["lock"])
    check_spec_lock(SPEC, lock)
    changed = copy.deepcopy(SPEC)
    changed["same_instant_order"]["seed"] += 1
    with pytest.raises(RecordError, match="7B.8.1"):
        check_spec_lock(changed, lock)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(surprise=1),
        lambda d: d.pop("start_time"),
        lambda d: d["instances"][0].update(surprise=1),
        lambda d: d["instances"][0].pop("routes"),
        lambda d: d["instances"][0].update(duration="model"),
        lambda d: d["instances"][0].update(lookahead=-1),
        lambda d: d["instances"][0].update(sampled=True),
        lambda d: d["instances"][0]["ports"].update(answer="message"),
        lambda d: d["connections"][0].pop(),
        lambda d: d["dynamic_instances"][0].update(max_instances=0),
        lambda d: d["same_instant_order"].update(kind="random"),
        lambda d: d["same_instant_order"].pop("senders"),
        lambda d: d.update(checkpoints=["5"]),
        # Validity rules: a repeated name, an unknown connection end, two managers.
        lambda d: d["instances"].append(copy.deepcopy(d["instances"][0])),
        lambda d: d["connections"].append(["s", "answer", "nobody", "in"]),
        lambda d: d["dynamic_instances"][0].update(managers=["w", "s"]),
    ],
)
def test_the_spec_reader_refuses_what_7b8_refuses(change: Any) -> None:
    document = copy.deepcopy(SPEC)
    change(document)
    with pytest.raises(RecordError):
        spec_from_document(document)


def test_initialization_refuses_a_timer_id_set_twice() -> None:
    spec = spec_from_document(SPEC)
    timers = {"w": [TimerSet("go", 1), TimerSet("go", 2)]}
    with pytest.raises(ReturnViolation) as caught:
        Scheduler(spec, timers)
    assert caught.value.kind is ViolationKind.DUPLICATE_TIMER_ID
    # Replay refuses the journal instead of raising (S7B 7B.5).
    with pytest.raises(RecordError, match="set twice"):
        _started(lambda: Fold.fresh(spec, timers))


def test_an_early_input_is_a_refusal_not_a_crash() -> None:
    records, commit = _busy_placement(0)
    from tests.support.fold_vectors import BUSY_LOCK
    from tests.support.schedule_harness import spec_from_json

    spec = spec_from_json(BUSY_LOCK)
    fold = Fold.fresh(spec, {"S": [TimerSet("go", 3)], "J": [TimerSet("go", 5)]})
    for record in records[1:]:
        fold.apply(record)
    with pytest.raises(RecordError, match="not after the batch"):
        fold.apply(commit)
