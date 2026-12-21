"""Reading a 1.0 run back from its journals: replay, verification, trajectory.

A history source gives the run's attempts, each attempt's records and the stored
documents (a working store, or a run export opened for reading). `replay_attempt`
folds one attempt with `apply` from its start: the checkpoint it was restored
from, or the instances' `initialize` results. Every published checkpoint is
verified on the way, a failure-boundary checkpoint by folding again without its
open calls (S7 7.8.4 verification). `run_trajectory` joins the attempts: each
attempt supersedes the previous ones after its start cut (S7 7.3.3).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import cast

from awere.attempt.checkpoints import (
    Checkpoint,
    HistorySource,
    commits_before_start,
    read_state,
)
from awere.attempt.fold import Fold
from awere.attempt.lockspec import check_spec_lock
from awere.attempt.records import (
    ATTEMPT_STARTED,
    CHECKPOINT_PUBLISHED,
    INITIALIZED,
    NON_CAUSAL,
    Record,
    RecordError,
    decode_timers,
    record_type,
    unpos,
)
from awere.attempt.replay_checks import Commits, Repetition, ReplayChecks
from awere.attempt.specdoc import spec_from_document
from awere.attempt.store import cited_object_from
from awere.lock.lock import Lock
from awere.logical_time.position import Position, after
from awere.schedule.model import ReturnViolation, SchedulerError, ScheduleSpec
from awere.schedule.records import EndRecord, Journal, Trajectory
from awere.schedule.state import LastCall


def checkpoint_of(source: HistorySource, value: object) -> Checkpoint:
    return Checkpoint.from_document(source.get_json(cited_object_from(value)))


def state_of(source: HistorySource, checkpoint: Checkpoint) -> dict[str, object]:
    return read_state(source, checkpoint)


def attempt_spec(attempt: Mapping[str, object]) -> ScheduleSpec:
    return spec_from_document(attempt["spec"])


@dataclass
class Replayed:
    """One attempt folded from its start."""

    attempt_id: str
    fold: Fold | None
    start: Checkpoint | None
    """The checkpoint the attempt was restored from, if any."""
    started: bool = False
    """A fresh attempt may have a journal start but no initialized scheduler."""
    cuts: dict[str, tuple[int, Journal | None, frozenset[str]]] = field(
        default_factory=dict
    )
    """For each published checkpoint name: its journal sequence, the scheduler
    journal of this attempt up to it (for joining attempts; None unless asked
    for in `replay_attempt`) and the execution ids of the batch records of the open
    calls the cut leaves out."""

    checkpoint_calls: dict[str, tuple[str, dict[str, LastCall | None]]] = field(
        default_factory=dict
    )
    """Publication digest and last calls of each selected checkpoint by name."""

    def trajectory_fold(self) -> Fold | None:
        """A fold vector can begin with initialization. Only a fresh start can
        have a trajectory before there is a scheduler to fold."""
        if self.fold is None and not self.started:
            raise RecordError(f"attempt {self.attempt_id} has no journal start")
        return self.fold


class _ReplayJournal:
    """The attempt being replayed, from which its fold rereads the records since its
    base (`Fold.track`), so that memory does not grow with the records since a
    checkpoint."""

    def __init__(self, source: HistorySource, attempt_id: str) -> None:
        self.source = source
        self.attempt_id = attempt_id
        self.current = 0
        """The sequence of the record being applied."""

    def position(self) -> int:
        return self.current

    def since(self, position: int) -> Iterator[Record]:
        for sequence, record in self.source.iterate(self.attempt_id, position + 1):
            if sequence >= self.current:
                return
            yield record

    def committed_at(self, execution: str) -> int | None:
        for sequence, record in self.source.iterate(self.attempt_id):
            if sequence >= self.current:
                break
            if (
                record.record_type == "run.committed"
                and record.payload["execution"] == execution
            ):
                return sequence
        return None

    def repeated_calls(self, repeated: Repetition) -> Commits:
        """Read only the prefix through this catch-up, retaining matching calls."""
        commits: Commits = {}
        wanted = repeated.executions()
        for attempt, _ in self.source.attempts():
            if attempt in repeated.attempts:
                t = 0
                for sequence, record in self.source.iterate(attempt):
                    if attempt == self.attempt_id and sequence >= self.current:
                        break
                    p = record.payload
                    if p.get("instance") != repeated.name:
                        continue
                    if record.record_type == "run.called":
                        t = cast(int, p["t"])
                    elif (
                        record.record_type == "run.committed"
                        and p["execution"] in wanted
                    ):
                        commits[str(p["execution"])] = (
                            attempt,
                            repeated.name,
                            t,
                            len(commits),
                        )
            if attempt == self.attempt_id:
                break
        return commits

    def removed_at(self, instance: str) -> Position | None:
        """Read a live retirement without keeping identity tombstones in state.

        An already ended instance has no live safe-time node; R4 permits its
        retirement without waiting for inputs that its earlier end already drops.
        """
        removal: Position | None = None
        ended = False
        for sequence, record in self.source.iterate(self.attempt_id):
            if sequence >= self.current:
                break
            p = record.payload
            if record.record_type == ATTEMPT_STARTED:
                begin = cast(Mapping[str, object], p.get("start") or {})
                if begin.get("kind") in ("restored", "derived"):
                    state = state_of(
                        self.source, checkpoint_of(self.source, begin["checkpoint"])
                    )
                    components = cast(
                        Mapping[str, Mapping[str, object]], state["components"]
                    )
                    ended = components.get(instance, {}).get("status") == "ended"
            elif record.record_type == "run.committed" and p["instance"] == instance:
                ended = cast(Mapping[str, object], p["result"]).get("end") is not None
            if (
                record.record_type == "run.dynamic_instance"
                and p["instance"] == instance
                and p["kind"] == "remove"
                and p["outcome"] == "removed"
            ):
                position = unpos(p["position"])
                assert position is not None
                removal = after(position)
            elif record.record_type == "run.framework_event" and instance in cast(
                Sequence[str], p.get("removed", ())
            ):
                return None if ended else removal
        return None


def _journal_copy(journal: Journal) -> Journal:
    return Journal(
        batches=list(journal.batches),
        outputs=list(journal.outputs),
        drops=list(journal.drops),
        ends=list(journal.ends),
        dynamic_instances=list(journal.dynamic_instances),
        cuts=list(journal.cuts),
        timer_cancels_unknown=list(journal.timer_cancels_unknown),
        late_deliveries=list(journal.late_deliveries),
    )


def _started(start: Callable[[], Fold]) -> Fold:
    """The fold an attempt starts from; a start the scheduler refuses (a timer of
    `run.initialized` before t0 or set twice, S7B 7B.5) refuses the journal."""
    try:
        return start()
    except (SchedulerError, ReturnViolation) as error:
        raise RecordError(f"the attempt's start cannot be folded: {error}") from error


def _selects_derived_start(
    source: HistorySource, checkpoint: Checkpoint, start: Mapping[str, object]
) -> bool:
    attempts = source.attempts()
    if not attempts or attempts[0][0] != checkpoint.attempt_id:
        return False
    original = attempts[0][1].get("start")
    return (
        isinstance(original, Mapping)
        and original.get("kind") == "derived"
        and original.get("content_digest") == start["content_digest"]
        and cited_object_from(start["checkpoint"]).digest == start["content_digest"]
    )


def replay_attempt(
    source: HistorySource,
    attempt_id: str,
    attempt: Mapping[str, object],
    *,
    stop: int | None = None,
    visit: Callable[[int, Record, Fold], None] | None = None,
    keep_cuts: Collection[str] | None = None,
    keep_journals: bool = True,
    call_history: Mapping[str, Replayed] | None = None,
    call_cuts: Collection[str] = (),
    source_calls: Mapping[str, LastCall | None] | None = None,
) -> Replayed:
    """Fold an attempt, verifying checkpoints, consequences and S7 7.8.4 checks.

    Args:
        stop: fold records up to this sequence only.
        visit: called after each record with the fold.
        keep_cuts: the checkpoints whose cut journal is kept (`Replayed.cuts`);
            None keeps every one. A journal copy per checkpoint costs memory in
            proportion to the records, so a caller names the cuts it joins at.
        keep_journals: False keeps no cut journal at all (only the sequences).

    Raises:
        RecordError: a record does not match the fold.
    """
    spec = attempt_spec(attempt)
    cited = attempt.get("lock")
    document = source.get_json(cited_object_from(cited)) if cited is not None else None
    routes = None
    lock = None
    if isinstance(document, Mapping) and document.get("format") == "awere.lock":
        # Replay verification (S7 7.8.4): the spec is the function of its lock. A
        # lock document that does not read is refused by export verification.
        lock = Lock.from_document(document)
        check_spec_lock(cast(Mapping[str, object], attempt["spec"]), lock)
        routes = cast(
            Mapping[str, Mapping[str, object]], lock.network.get("routes", {})
        )
    full = cast(Mapping[str, object], attempt["recording"])["messages"] == "full"
    fold: Fold | None = None
    start: Checkpoint | None = None
    replayed = Replayed(attempt_id, None, None)
    journal = _ReplayJournal(source, attempt_id)
    ticks: int | None = None

    def timebase() -> int:
        nonlocal ticks
        if ticks is None:
            timed_lock = cast(
                Mapping[str, object],
                source.get_json(cited_object_from(attempt["lock"])),
            )
            ticks = cast(int, timed_lock["timebase"])
        return ticks

    checks = ReplayChecks(
        timebase,
        journal.committed_at,
        journal.removed_at,
        routes,
        lock,
        journal.repeated_calls,
        objects=source.objects,
        full=full,
    )
    for sequence, record in source.iterate(attempt_id):
        if stop is not None and sequence > stop:
            break
        journal.current = sequence
        checks.apply(sequence, record, fold)
        if fold is None:
            if record.record_type == ATTEMPT_STARTED:
                replayed.started = True
                begin = cast(Mapping[str, object], record.payload["start"])
                if begin["kind"] != "fresh":
                    start = checkpoint_of(source, begin["checkpoint"])
                    fold = _started(
                        lambda: Fold.from_state(
                            spec, state_of(source, start), full=full
                        )
                    )
                    inherited = None
                    if source_calls is not None and (
                        begin["kind"] == "derived"
                        or (
                            start.kind == "derived_start"
                            and _selects_derived_start(source, start, begin)
                        )
                    ):
                        inherited = source_calls
                    if (
                        call_history is not None
                        and (owner := call_history.get(start.attempt_id)) is not None
                    ):
                        selected = owner.checkpoint_calls.get(start.name)
                        if (
                            selected is not None
                            and selected[0] == begin["content_digest"]
                        ):
                            inherited = selected[1]
                    if inherited is not None:
                        fold.scheduler.inherit_last_calls(inherited)
                    fold.track(
                        journal,
                        prior_commits=partial(commits_before_start, source, start),
                    )
                    fold.apply(record)
                continue
            if record.record_type == INITIALIZED:
                initial = {
                    name: decode_timers(value)
                    for name, value in cast(
                        Mapping[str, object], record.payload["timers"]
                    ).items()
                }
                fold = _started(lambda: Fold.fresh(spec, initial, full=full))
                fold.track(journal)
                fold.apply(record)
                continue
            if record_type(record.record_type).kind not in NON_CAUSAL:
                raise RecordError(
                    f"{record.record_type} before the attempt's start state"
                )
            continue
        fold.apply(record)
        if record.record_type == CHECKPOINT_PUBLISHED:
            name = cast(str, record.payload["name"])
            if name in call_cuts:
                digest = cast(str, record.payload["content_digest"])
                replayed.checkpoint_calls[name] = (digest, fold.scheduler.last_calls())
            open_calls = fold.batches_of(
                cast(Sequence[str], record.payload.get("excluded") or ())
            )
            if not keep_journals or (keep_cuts is not None and name not in keep_cuts):
                replayed.cuts[name] = (sequence, None, open_calls)
            elif open_calls:
                # The cut leaves out the open calls: their batches are not in it.
                replayed.cuts[name] = (
                    sequence,
                    _journal_without(fold.records(), open_calls),
                    open_calls,
                )
            else:
                replayed.cuts[name] = (
                    sequence,
                    _journal_copy(fold.records()),
                    open_calls,
                )
        if visit is not None:
            visit(sequence, record, fold)
    for repeated in checks.catching_up.values():
        repeated.check(journal.repeated_calls(repeated))
    if fold is not None and fold.expected:
        if stop is None:
            raise RecordError(
                "the journal ends before the consequences of its last record"
            )
    replayed.fold = fold
    replayed.start = start
    return replayed


def _journal_without(journal: Journal, open_calls: Collection[str]) -> Journal:
    """The attempt journal at a failure-boundary cut: without its open calls.

    `open_calls` are the execution ids of their batch records. An open call has a
    batch but no commit; leaving it out is all that differs.
    """
    copy = _journal_copy(journal)
    copy.batches = [b for b in copy.batches if b.execution not in open_calls]
    return copy


def _merge(parts: Sequence[Journal]) -> Journal:
    merged = Journal()
    for journal in parts:
        merged.batches.extend(journal.batches)
        merged.outputs.extend(journal.outputs)
        merged.drops.extend(journal.drops)
        merged.ends.extend(journal.ends)
        merged.dynamic_instances.extend(journal.dynamic_instances)
        merged.cuts.extend(journal.cuts)
    return merged


def join_points(
    source: HistorySource, attempts: Sequence[tuple[str, Mapping[str, object]]]
) -> set[tuple[str, str]]:
    """The checkpoints (attempt id, name) that a later attempt was restored from.

    Only at these cuts does the trajectory continue an earlier attempt (S7 7.3.3).
    """
    found: set[tuple[str, str]] = set()
    for _, attempt in attempts:
        begin = cast(Mapping[str, object], attempt["start"])
        if begin.get("checkpoint") is None:
            continue
        start = checkpoint_of(source, begin["checkpoint"])
        if start.kind != "derived_start":
            found.add((start.attempt_id, start.name))
    return found


def run_trajectory(source: HistorySource) -> Trajectory:
    """The trajectory of the run: the latest attempt after its start cut.

    Each attempt restored from a checkpoint of an earlier attempt supersedes that
    attempt after the checkpoint's cut; the earlier records stay as evidence.
    The latest attempt's end record ends the trajectory.

    Raises:
        RecordError: a record does not match the fold.
    """
    parts, end, _ = _joined(source, None)
    return Trajectory.of(_merge(parts), end)


def journal_until(source: HistorySource, until: Checkpoint) -> Journal:
    """The records of the run's trajectory up to the cut of its checkpoint
    `until`: what a run restored or derived from it continues. A derived run's
    own starting checkpoint has none (its trajectory begins there).

    Raises:
        RecordError: a record does not match the fold, or the run did not
            publish `until`.
    """
    if until.kind == "derived_start":
        return Journal()
    parts, _, _ = _joined(source, until)
    return _merge(parts)


def joined_trajectory(
    prefixes: Sequence[tuple[HistorySource, Checkpoint]], source: HistorySource
) -> Trajectory:
    """Fold lineage prefixes in order, then the run, carrying calls across their cuts."""
    parts: list[Journal] = []
    calls = None
    for earlier, cut in prefixes:
        if cut.kind != "derived_start":
            prefix, _, calls = _joined(earlier, cut, source_calls=calls)
            parts.extend(prefix)
    current, end, _ = _joined(source, None, source_calls=calls)
    return Trajectory.of(_merge([*parts, *current]), end)


def attempt_chain(
    source: HistorySource, until: Checkpoint | None
) -> list[tuple[str, dict[str, object]]]:
    """The attempts a trajectory joins: all of them, or those up to the attempt of the
    checkpoint `until`.

    Raises:
        RecordError: The run has no attempt, or none of `until`'s.
    """
    attempts = source.attempts()
    if not attempts:
        raise RecordError("the run has no attempt")
    if until is not None:
        ids = [attempt_id for attempt_id, _ in attempts]
        if until.attempt_id not in ids:
            raise RecordError(f"the run has no attempt {until.attempt_id}")
        attempts = attempts[: ids.index(until.attempt_id) + 1]
    return attempts


def _joined(
    source: HistorySource,
    until: Checkpoint | None,
    *,
    source_calls: Mapping[str, LastCall | None] | None = None,
) -> tuple[list[Journal], EndRecord | None, Mapping[str, LastCall | None] | None]:
    """The attempt journals the trajectory joins, ending with the latest attempt,
    or with the cut of the checkpoint `until`; and the end (None with `until`)."""
    attempts = attempt_chain(source, until)
    joins = join_points(source, attempts)
    if until is not None:
        joins.add((until.attempt_id, until.name))
    replayed: dict[str, Replayed] = {}
    for attempt_id, attempt in attempts:
        cuts = {name for owner, name in joins if owner == attempt_id}
        replayed[attempt_id] = replay_attempt(
            source,
            attempt_id,
            attempt,
            keep_cuts=cuts,
            call_history=replayed,
            call_cuts=cuts,
            source_calls=source_calls,
        )
    attempt_id = attempts[-1][0]
    final = replayed[attempt_id].trajectory_fold()
    calls = None
    if until is None:
        parts = [final.records() if final is not None else Journal()]
    else:
        parts = [_cut_journal(replayed[attempt_id], until)]
        selected = replayed[attempt_id].checkpoint_calls.get(until.name)
        calls = None if selected is None else selected[1]
    while True:
        start = replayed[attempt_id].start
        # A derived run starts from a checkpoint the derive wrote (a derived
        # start), which no journal publishes: the trajectory begins there, also
        # for a later attempt restored from it.
        if (
            start is None
            or start.kind == "derived_start"
            or start.attempt_id not in replayed
            or start.attempt_id == attempt_id
        ):
            break
        parts.insert(0, _cut_journal(replayed[start.attempt_id], start))
        attempt_id = start.attempt_id
    end = None if until is not None or final is None else final.scheduler.end
    return parts, end, calls


def _cut_journal(replayed: Replayed, checkpoint: Checkpoint) -> Journal:
    if checkpoint.name not in replayed.cuts:
        raise RecordError(
            f"checkpoint {checkpoint.name} is not in {checkpoint.attempt_id}"
        )
    journal = replayed.cuts[checkpoint.name][1]
    assert journal is not None
    return journal
