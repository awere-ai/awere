"""Recording corrections and checkpoint checks (S7B 7B.3–7B.4)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from typing import Any, cast
from unittest.mock import Mock

import pytest

from awere.attempt.fold import Fold
from awere.attempt.records import (
    CHECKPOINT_PUBLISHED,
    Record,
    RecordError,
    value_digest,
    written_version,
)
from awere.base.protocol.handshake import FrameworkProfile
from awere.base.protocol.objects import MemoryObjectBackend
from awere.protocol.framework import FrameworkConnection
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    DurationSource,
    Output,
    PortKind,
    Result,
    ScheduleSpec,
    TimerSet,
)
from awere.storage.record_roles import require_version


def test_refusal_does_not_publish_unrecorded_elapsed() -> None:
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("M", duration=DurationSource.MEASURED),
            ComponentDecl("A"),
            ComponentDecl("R"),
        ),
        connections=(Connection("A", "out", "R", "in"),),
        max_messages=1,
    )
    initial = {"M": [TimerSet("start", 0)], "A": [TimerSet("start", 0)], "R": []}
    live = Fold.fresh(spec, initial)
    measured = live.call("M")
    sender = live.call("A")
    committed = live.offer(
        "A",
        Result(0, outputs=(Output("out", "x"),)),
        execution=sender.request.execution,
    )
    refused = live.offer(
        "M", Result(1), execution=measured.request.execution, elapsed={"M": 100}
    )
    assert refused.violation is not None
    assert "elapsed" not in refused.records[0].payload
    assert live.scheduler.end is None  # Progress would settle the message limit.
    replay = Fold.fresh(spec, initial)
    for record in (
        *measured.records,
        *sender.records,
        *committed.records,
        *refused.records,
    ):
        replay.apply(record)
    assert replay.scheduler.state(include_flights=True) == live.scheduler.state(
        include_flights=True
    )
    assert replay.step({"M": 100})[1]  # The recorded progress settles that limit.


@pytest.mark.parametrize("full", [True, False])
@pytest.mark.parametrize("receiver", [None, "R"])
def test_refused_values_follow_recording_and_keep_framework_values(
    full: bool, receiver: str | None
) -> None:
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("A", ports={"pop": PortKind.DYNAMIC_INSTANCE_REQUEST}),
        )
    )
    initial = {"A": [TimerSet("start", 0)]}
    fold = Fold.fresh(spec, initial, full=full)
    call = fold.call("A")
    value = {"private": "ordinary output"}
    request = {"kind": "add", "group": "agents", "reference": "r"}
    result = Result(
        -1, outputs=(Output("out", value, receiver=receiver), Output("pop", request))
    )
    offer = fold.offer("A", result, execution=call.request.execution)
    record = offer.records[0]
    encoded = cast(Mapping[str, Any], record.payload["result"])
    assert encoded["outputs"][0]["value" if full else "value_digest"] == (
        value if full else value_digest(value)
    )
    assert encoded["outputs"][1]["value"] == request
    assert written_version(record) == 1
    assert encoded["outputs"][0]["receiver"] == receiver
    replay = Fold.fresh(spec, initial, full=full)
    for item in (*call.records, *offer.records):
        replay.apply(item)
    assert replay.scheduler.state(include_flights=True) == fold.scheduler.state(
        include_flights=True
    )


def test_full_refusals_without_outputs_use_the_current_version() -> None:
    spec = ScheduleSpec(instances=(ComponentDecl("A"),))
    fold = Fold.fresh(spec, {"A": [TimerSet("start", 0)]})
    call = fold.call("A")
    offer = fold.offer("A", Result(-1), execution=call.request.execution)
    record = offer.records[0]
    assert written_version(record) == 1
    for version in (0, 2):
        with pytest.raises(ValueError, match="reads version 1"):
            require_version(record.record_type, version)


class Journal:
    def __init__(self) -> None:
        self.records: list[Record] = []

    def position(self) -> int:
        return len(self.records)

    def since(self, position: int) -> Iterable[Record]:
        return self.records[position:]


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("corrupt", [False, True])
def test_excluded_publication_is_compared_with_memory_or_external_tracking(
    external: bool, corrupt: bool
) -> None:
    spec = ScheduleSpec(instances=(ComponentDecl("A"),))
    initial = {"A": [TimerSet("start", 0)]}
    journal = Journal()
    fold = Fold.fresh(spec, initial).track(journal if external else None)
    expected = fold.digest()
    call = Fold.fresh(spec, initial).call("A")
    for item in call.records:
        journal.records.append(item)
        fold.apply(item)
    publication = Record(
        CHECKPOINT_PUBLISHED,
        {
            "state_digest": "sha256:" + "0" * 64 if corrupt else expected,
            "excluded": [call.request.execution],
        },
    )
    journal.records.append(
        publication
    )  # A stored source includes the publication itself.
    if corrupt:
        with pytest.raises(RecordError, match="published checkpoint"):
            fold.apply(publication)
    else:
        fold.apply(publication)
        assert "A" in fold.calls  # Verification does not change the live state.


def test_excluded_publication_without_a_prefix_is_refused() -> None:
    spec = ScheduleSpec(instances=(ComponentDecl("A"),))
    fold = Fold.fresh(spec, {"A": [TimerSet("start", 0)]})
    call = fold.call("A")
    with pytest.raises(RecordError, match="does not track"):
        fold.apply(
            Record(
                CHECKPOINT_PUBLISHED,
                {"state_digest": "ignored", "excluded": [call.request.execution]},
            )
        )


@pytest.mark.parametrize("external", [False, True])
def test_successive_publications_with_different_excluded_calls(external: bool) -> None:
    spec = ScheduleSpec(instances=(ComponentDecl("A"), ComponentDecl("B")))
    initial = {name: [TimerSet("start", 0)] for name in ("A", "B")}
    journal = Journal()
    replay = Fold.fresh(spec, initial).track(journal if external else None)
    live = Fold.fresh(spec, initial)

    def apply(records: Iterable[Record]) -> None:
        for record in records:
            journal.records.append(record)
            replay.apply(record)

    for name in ("A", "B"):
        digest = live.digest()
        call = live.call(name)
        apply(call.records)
        apply(
            [
                Record(
                    CHECKPOINT_PUBLISHED,
                    {"state_digest": digest, "excluded": [call.request.execution]},
                )
            ]
        )
        offer = live.offer(name, Result(0), execution=call.request.execution)
        apply(offer.records)
    assert replay.digest() == live.digest()


def test_digest_recording_keeps_full_result_identity_as_a_fact() -> None:
    spec = ScheduleSpec(instances=(ComponentDecl("A"),))
    initial = {"A": [TimerSet("start", 0)]}
    live = Fold.fresh(spec, initial, full=False)
    call = live.call("A")
    offer = live.offer(
        "A",
        Result(0, outputs=(Output("out", "private"),)),
        execution=call.request.execution,
    )
    commit = offer.records[0]
    changed = Record(
        commit.record_type, {**commit.payload, "result_digest": "sha256:" + "0" * 64}
    )
    replay = Fold.fresh(spec, initial, full=False)
    for record in (*call.records, changed, *offer.records[1:]):
        replay.apply(record)
    assert replay.digest() == live.digest()


def test_measured_progress_starts_at_write_and_stops_at_answer_including_receipts() -> (
    None
):
    async def main() -> None:
        connection: Any = FrameworkConnection(
            asyncio.StreamReader(),
            Mock(spec=asyncio.StreamWriter),
            FrameworkProfile(expected_instance="A"),
            MemoryObjectBackend(),
        )
        connection.instance = "A"
        connection._receipts = [[110, 190]]
        connection._state = "running"
        written = asyncio.Event()

        async def send(*args: object, **kwargs: object) -> tuple[int, int]:
            assert connection.measured_elapsed_ns(200) is None
            assert connection.measuring_since_ns() is None
            assert not written.is_set()
            return 1, 100

        def wake() -> None:
            assert connection.measuring_since_ns() == 100
            assert connection.measured_elapsed_ns(200) == 100
            written.set()

        connection.send_message = send
        connection.hooks.advance_written = wake
        call = asyncio.create_task(connection._call("advance", None))
        await asyncio.wait_for(written.wait(), 5)
        flight = connection._inflight["A"]
        flight.received_ns = 250
        assert connection.measuring_since_ns() is None
        assert connection.measured_elapsed_ns(1000) == 150
        flight.kind = "capture"
        assert connection.measured_elapsed_ns(1000) is None
        connection._inflight.clear()
        assert connection.measured_elapsed_ns(1000) is None
        flight.future.set_result(None)
        await call

    asyncio.run(main())


def test_a_message_cannot_claim_its_own_digest() -> None:
    from awere.attempt.records import encode_output
    from awere.logical_time.position import Position
    from awere.schedule.model import Output, value_digest
    from awere.schedule.records import OutputRecord, trajectory_output

    shaped = {"awere.digest": value_digest(1)}
    assert value_digest(shaped) != value_digest(1)
    assert encode_output(Output("out", shaped), full=False)[
        "value_digest"
    ] == value_digest(shaped)
    assert trajectory_output(
        OutputRecord("A", Position(0, 1), 0, "out", shaped, None, None, ())
    )["value"] == value_digest(shaped)


def test_only_digest_recording_counts_as_a_message_gap() -> None:
    from awere.attempt.records import encode_output
    from awere.export.completeness import PayloadTally
    from awere.values.common import freeze_portable

    message = Output("out", {"awere.digest": value_digest(1)})
    outputs = [encode_output(message, full=full) for full in (True, False)]
    tally = PayloadTally()
    # Exercise the payload counter alone. A journal commit cannot mix levels.
    tally._add_outputs(freeze_portable({"result": {"outputs": outputs}}))
    assert (tally.saved_messages, tally.message_gaps) == (1, 1)


@pytest.mark.parametrize("queue", ["pending", "held", "parked", "feed"])
def test_digest_state_cannot_be_a_checkpoint(queue: str) -> None:
    from awere.attempt.checkpoints import checkpoint_state
    from awere.attempt.fold import comparable

    message = {"value": {"awere.digest": value_digest(1)}}
    component: dict[str, Any] = {"pending": [], "held": []}
    state: dict[str, Any] = {"components": {"A": component}, "feed": []}
    (state if queue == "feed" else component)[queue] = [message]
    assert checkpoint_state(state) == state
    folded = comparable(state, full=False)
    assert comparable(cast(dict[str, Any], folded), full=False) == folded
    with pytest.raises(RecordError, match="exact message"):
        checkpoint_state(folded)
