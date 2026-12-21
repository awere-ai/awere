"""Catch-up scripts: the journaled calls of one component, from a shadow fold (S10 10.6).

Catch-up brings only the failed component to its state at its last commit. Its
script is computed from the journal by folding a **shadow** state, a `Fold` of
its own that never touches the live timer table or `wake_on`: the shadow rebuilds
each journaled request (inputs with their values, timers, bound, execution id)
exactly as it was handed over, and pairs it with the journaled result. The
script starts from the component's last author snapshot, or, without one, from
its `initialize` at the run's start (or at its add, for a dynamic instance), possibly
across attempts.

Preconditions (S10 10.6 item 4): every attempt in the range records messages in
full, and every stream into the component has `exact` or `delivered_as_recorded`
fidelity.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import cast

from awere.attempt.checkpoints import Checkpoint
from awere.attempt.fold import Fold
from awere.attempt.history import HistorySource, attempt_spec, checkpoint_of, state_of
from awere.attempt.records import (
    CALL,
    COMMIT,
    INITIALIZED,
    INSTANCE_INITIALIZED,
    NON_CAUSAL,
    RecordError,
    base_execution,
    decode_result,
    decode_timers,
    record_type,
)
from awere.base.refusal import Refusal, RefusalClass
from awere.schedule.model import CallRequest, Result, ScheduleSpec, TimerSet

APPROXIMATE = "approximate"


class NoCatchUp(Exception):
    """Catch-up is not possible; the run holds with this reason."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(str(refusal))
        self.refusal = refusal


@dataclass(frozen=True, slots=True)
class Initialize:
    """`initialize` at `t0`; the journaled timers must come back."""

    t0: int
    timers: tuple[TimerSet, ...]
    group: str | None = None
    name: str | None = None
    config: object = None


@dataclass(frozen=True, slots=True)
class Replay:
    """A journaled call and its journaled result."""

    request: CallRequest
    expected: Result


@dataclass
class Script:
    """What a fresh host runs to reach the component's state at its last commit."""

    instance: str
    snapshot: Checkpoint | None = None
    """Restore this checkpoint's snapshot first, at the component's τ there."""
    steps: list[Initialize | Replay] = field(default_factory=list)
    attempts: list[str] = field(default_factory=list)

    @property
    def calls(self) -> int:
        return sum(1 for step in self.steps if isinstance(step, Replay))


@dataclass(frozen=True, slots=True)
class Segment:
    """Records of one attempt to fold, from a base, up to a sequence."""

    attempt_id: str
    start_sequence: int
    stop_sequence: int
    checkpoint: Checkpoint | None
    """The base state; None folds the attempt from its fresh start."""
    reissue: bool = False


def recording_refusal(instance: str, why: str) -> Refusal:
    return Refusal(
        "catch_up_preconditions_failed",
        f"catch-up of {instance}",
        why,
        "enable full recording",
        RefusalClass.ENGINEERING,
    )


def chain(
    source: HistorySource,
    attempts: Mapping[str, Mapping[str, object]],
    attempt_id: str,
    stop: int,
    instance: str,
) -> list[Segment]:
    """Segments from the run's fresh start up to `stop` of `attempt_id`.

    Raises:
        NoCatchUp: the run was derived, so its start lies in another run.
    """
    attempt = attempts[attempt_id]
    start = cast(Mapping[str, object], attempt["start"])
    if start["kind"] == "fresh":
        return [Segment(attempt_id, 1, stop, None)]
    checkpoint = checkpoint_of(source, start["checkpoint"])
    origin = checkpoint.journal
    previous = cast(str | None, origin.get("attempt"))
    if previous is None or previous not in attempts or start["kind"] == "derived":
        raise NoCatchUp(
            Refusal(
                "catch_up_path_unavailable",
                f"catch-up of {instance}",
                f"{instance} has no snapshot, and its journaled calls before the "
                "run's starting checkpoint are in another run",
                "declare `snapshot` for the component, or restore from a checkpoint "
                "of the source run",
                RefusalClass.ENGINEERING,
            )
        )
    before = chain(source, attempts, previous, cast(int, origin["sequence"]), instance)
    return [*before, Segment(attempt_id, 1, stop, checkpoint)]


def build_script(
    source: HistorySource,
    instance: str,
    segments: Sequence[Segment],
    *,
    snapshot: Checkpoint | None,
    fidelity: Mapping[str, Mapping[str, str]],
) -> Script:
    """Fold the segments in a shadow state and collect the instance's steps.

    Raises:
        NoCatchUp: recording or fidelity preconditions fail.
        RecordError: the journal does not fold.
    """
    attempts = dict(source.attempts())
    script = Script(instance, snapshot)
    for segment in segments:
        attempt = attempts[segment.attempt_id]
        recording = cast(Mapping[str, object], attempt["recording"])
        if recording["messages"] != "full":
            raise NoCatchUp(
                recording_refusal(
                    instance,
                    f"attempt {segment.attempt_id} recorded messages as digests only, "
                    "so the inputs to replay are not in the journal",
                )
            )
        spec = attempt_spec(attempt)
        for connection in spec.connections:
            if (
                connection.receiver == instance
                and fidelity.get(connection.sender, {}).get(connection.out_port)
                == APPROXIMATE
            ):
                raise NoCatchUp(
                    recording_refusal(
                        instance,
                        f"stream {connection.sender}.{connection.out_port} has "
                        "approximate fidelity, so its recorded payloads are not the "
                        "delivered ones",
                    )
                )
        script.attempts.append(segment.attempt_id)
        _segment_steps(source, script, segment, spec, attempt)
    return script


def _segment_steps(
    source: HistorySource,
    script: Script,
    segment: Segment,
    spec: ScheduleSpec,
    attempt: Mapping[str, object],
) -> None:
    instance = script.instance
    fold: Fold | None = None
    if segment.checkpoint is not None:
        fold = Fold.from_state(spec, state_of(source, segment.checkpoint), keep=False)
        if segment.reissue:
            fold.reissue = {
                _base(cast(str, item["execution"])): item
                for item in segment.checkpoint.excluded
            }
    for sequence, record in source.iterate(segment.attempt_id, segment.start_sequence):
        if sequence > segment.stop_sequence:
            break
        if fold is None:
            if record.record_type == INITIALIZED:
                timers = {
                    name: decode_timers(value)
                    for name, value in cast(
                        Mapping[str, object], record.payload["timers"]
                    ).items()
                }
                fold = Fold.fresh(spec, timers, keep=False)
                fold.apply(record)
                if instance in timers and script.snapshot is None:
                    script.steps.append(Initialize(spec.start_time, timers[instance]))
            elif record_type(record.record_type).kind not in NON_CAUSAL and (
                record.record_type != "run.attempt_started"
            ):
                raise RecordError(
                    f"{record.record_type} before the attempt's start state"
                )
            continue
        fold.apply(record)
        payload = record.payload
        if (
            record.record_type == INSTANCE_INITIALIZED
            and payload["instance"] == instance
        ):
            if script.snapshot is None:
                script.steps.append(
                    Initialize(
                        cast(int, payload["add_time"]),
                        decode_timers(payload["timers"]),
                        group=cast(str, payload["group"]),
                        name=cast(str, payload["name"]),
                        config=payload["config"],
                    )
                )
        elif record.record_type == COMMIT and payload["instance"] == instance:
            request = fold.last_request[instance]
            script.steps.append(
                Replay(
                    replace(request, execution=cast(str, payload["execution"])),
                    decode_result(payload["result"]),
                )
            )
        elif record.record_type == CALL:
            continue
    del attempt


def _base(execution: str) -> str:
    return base_execution(execution)
