"""Run export completeness: claims derived from run facts (S7 7.4.4, S7A 7A.2).

Construction and verification gather the same `RunFacts` per run, from the
store or from the verified run export, and derive the payload coverage, the
completeness classification and the warnings with one function.
"""

from __future__ import annotations

import zipfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, cast

from awere.attempt.recordings import RecordingSelection, charged_interval
from awere.attempt.replay_checks import Commits, Repetition, RetryChecks
from awere.attempt.stream_checks import ReplyStream, check_stream
from awere.base.canonical import JsonValue, canonical_bytes, require_canonical_json
from awere.export.container import (
    exact_object,
    read_structural_object,
    require_sequence,
)
from awere.export.run_export import RunExportError
from awere.export.sealing import Members
from awere.storage.core.codec import parse_cited_object
from awere.values.common import CitedObjectReference, FrozenMap, Sha256Digest
from awere.values.recording import MessageLevel
from awere.values.storage import ObjectStore

type LockFacts = tuple[str, tuple[str, ...]]
"""Default message recording level and approximate output streams of one lock."""


RUN_PREFIX = "run."
"""The record types of a contract 1.0 journal (`awere.attempt.records.PREFIX`)."""
CHECKPOINT_PUBLISHED = RUN_PREFIX + "checkpoint_published"
"""The record that owns a contract 1.0 checkpoint (S7 7.11)."""
ATTEMPT_ENDED = RUN_PREFIX + "attempt_ended"
"""The record that ends an attempt and names its state (S10 10.2)."""
ATTEMPT_STARTED = RUN_PREFIX + "attempt_started"
"""The record that starts an attempt, from a checkpoint if it is derived (S7 7.3.5)."""
COMMIT = RUN_PREFIX + "committed"
"""The record that carries a contract 1.0 call's outputs (S7 7.6.1)."""
FAILURE = RUN_PREFIX + "failed"
"""A failure record; its `log` is a stored host log, private data (S5 5.12 item 4)."""


@dataclass(frozen=True)
class RouteUse:
    """Distinct combinations compared with grants once the lock is available."""

    source: str
    key: str | None
    execution: bool
    outside: bool
    mode: str | None
    denied: bool
    intent: bool
    repeated: bool
    authority: str | None
    credential: str | None
    lost: bool


class CommitIndex(Protocol):
    """The exporter's scratch database orders calls across attempt boundaries."""

    source: ObjectStore

    def add_commit(
        self, attempt: str, ordinal: int, execution: str, name: str, t: int
    ) -> None: ...

    def commits(self, attempt: str) -> Iterator[tuple[str, str, int]]: ...


class JournalFacts:
    """Observations needed to compare a stream with its lock and terminal metadata.

    Retain identities, counts and open calls, never the history of result payloads.
    """

    def __init__(self, index: CommitIndex | None = None) -> None:
        self.initialized = False
        self.misplaced_boundary = False
        self.end: Mapping[str, Any] | None = None
        self.retries = 0
        self.retry_checks = RetryChecks()
        self.streams: dict[int, ReplyStream] = {}
        self.full = True
        self.diverged: set[str] = set()
        self.boundaries: set[str] = set()
        self.hosts: set[str] = set()
        self.added: set[str] = set()
        self.removed: set[str] = set()
        self.calls: dict[str, tuple[str, int]] = {}
        self.failed: dict[str, str] = {}
        self.closed: set[str] = set()
        self.sequences: dict[str, int] = {}
        self.catchup: dict[str, Repetition] = {}
        self.index = index
        self.commit_count = 0
        self.repetitions: list[tuple[int, Repetition]] = []
        self.attempt = ""
        self.ports: set[tuple[str, str, bool]] = set()
        self.result_mismatch = False
        self.grants: set[RouteUse] = set()
        self.pending: dict[int, tuple[object, ...]] = {}
        self.settled: set[int] = set()
        self.recording_selections: dict[int, RecordingSelection] = {}

    def observe(self, kind: str, p: Mapping[str, Any]) -> None:
        name = p.get("instance")
        self.retry_checks.observe(kind, p)
        if kind in ("run.ended", "run.stopped") and any(
            row[1] is not None for row in self.pending.values()
        ):
            raise RunExportError("open network request at execution fence")
        if kind == ATTEMPT_STARTED:
            self.attempt = p["attempt"]
            self.full = p["recording"]["messages"] == "full"
            self.recording_selections.clear()
        elif kind == "run.recording_selected":
            number, index, route = p["network"], p["entry"], p["route"]
            if (
                number in self.recording_selections
                or number in self.settled
                or number in self.pending
            ):
                raise RunExportError("duplicate recording selection")
            if (
                type(index) is not int
                or index < 0
                or type(p.get("position", index)) is not int
            ):
                raise RunExportError("invalid recording entry index")
            self.recording_selections[number] = RecordingSelection(
                p["execution"],
                route,
                index,
                p.get("cursor", route),
                p.get("position", index),
            )
        elif kind == "run.initialized":
            self.initialized = True
        elif kind == "run.ended":
            if self.end is not None:
                raise RunExportError("duplicate run end")
            self.end = p
        elif kind == "run.host_started":
            if (
                not isinstance(name, str)
                or name in self.removed
                or self.end is not None
            ):
                raise RunExportError("host outside its instance lifetime")
            if name not in self.added:
                self.hosts.add(name)
        elif kind == "run.framework_event":
            self.removed.update(p["removed"])
        elif kind == "run.called":
            self.calls[p["execution"]] = (p["instance"], p["t"])
        elif kind == "run.retried":
            self.retries += 1
            base, _, suffix = p["failed"].partition("/retry-")
            if (
                self.failed.pop(p["failure"], None) != p["failed"]
                or p["retry"] != int(suffix or "0") + 1
                or p["execution"] != f"{base}/retry-{p['retry']}"
            ):
                raise RunExportError("retry has no matching failure")
            self.calls[p["execution"]] = self.calls.pop(p["failed"])
        elif kind == CHECKPOINT_PUBLISHED and p.get("kind") == "failure_boundary":
            self.boundaries.add(p["name"])
        elif kind == "run.caught_up":
            if p["phase"] == "started":
                if p["instance"] in self.catchup:
                    raise RunExportError("nested catch-up")
                repeated_call = Repetition(p)
                self.catchup[p["instance"]] = repeated_call
                self.repetitions.append((self.commit_count, repeated_call))
            else:
                self.catchup.pop(p["instance"]).close(p)
                if p["phase"] == "diverged":
                    self.diverged.add(p["instance"])
        elif kind == "run.evidence":
            source = p["instance"]
            repeated = source in self.catchup
            execution = p["execution"]
            if execution is None and not repeated:
                ids = [e for e, (owner, _) in self.calls.items() if owner == source]
                execution = ids[0] if len(ids) == 1 else None
            sequence = self.sequences
            if repeated and isinstance(execution, str):
                self.catchup[source].observe(execution)
                sequence = self.catchup[source].sequence
            if (
                not isinstance(execution, str)
                or p["tag"] != ("caught_up" if repeated else None)
                or not repeated
                and (
                    self.calls.get(execution, (None, None))[0] != source
                    or execution in self.closed
                    or self.end is not None
                )
                or type(p["sequence"]) is not int
                or p["sequence"] != sequence.get(execution, 0) + 1
            ):
                raise RunExportError(
                    "evidence differs from the open advance or its sequence"
                )
            sequence[execution] = p["sequence"]
        elif kind == "run.network":
            self._network(p)
        elif kind in (COMMIT, "run.rejected", FAILURE):
            e = p["position"]["failed_execution"] if kind == FAILURE else p["execution"]
            if e is not None and any(
                identity[1] == e for identity in self.pending.values()
            ):
                raise RunExportError("open network request at execution fence")
            if kind == FAILURE:
                if e is not None:
                    if p["phase"] != "catch_up" and self.calls[e][0] != name:
                        raise RunExportError("failure differs from open execution")
                    self.failed[p["failure"]] = e
                    self.closed.add(e)
                return
            if e in self.closed or self.calls[e][0] != name:
                raise RunExportError("answer differs from open execution")
            if kind == COMMIT:
                _, t = self.calls.pop(e)
                if self.index is not None:
                    self.index.add_commit(
                        self.attempt, self.commit_count, e, p["instance"], t
                    )
                self.commit_count += 1
            else:
                self.closed.add(e)
            self.sequences.pop(e, None)
            result = p["result"]
            if kind == COMMIT:
                self.added.update(p["added"])
                if (
                    Sha256Digest.from_bytes(canonical_bytes(result)).value
                    != p["result_digest"]
                ):
                    self.result_mismatch = True
            for output in result["outputs"]:
                digest = "value_digest" in output
                if digest == ("value" in output):
                    raise RunExportError("output must have one value or digest")
                if digest:
                    Sha256Digest(output["value_digest"])
                self.ports.add((p["instance"], output["port"], digest))
        elif kind == ATTEMPT_ENDED and self.pending:
            raise RunExportError("open network request at attempt end")

    def check_repetitions(self, commits: Commits, wanted: set[str]) -> None:
        """Index only repeated calls, in attempt order and before each catch-up."""
        if not wanted:
            return
        assert self.index is not None
        rows = self.index.commits(self.attempt)
        indexed = 0

        def advance(stop: int) -> None:
            nonlocal indexed
            while indexed < stop:
                e, name, t = next(rows)
                if e in wanted:
                    commits[e] = (self.attempt, name, t, len(commits))
                indexed += 1

        for before, repeated in self.repetitions:
            advance(before)
            repeated.check(commits)
        advance(self.commit_count)

    def _network(self, p: Mapping[str, Any]) -> None:
        source, e, key, n, phase = (
            p[k] for k in ("source", "execution", "route", "network", "phase")
        )
        if n in self.settled:
            raise RunExportError("network number already settled")
        catchup = source in self.catchup
        if catchup and e is not None:
            if type(p["t"]) is not int:
                raise RunExportError("missing catch-up call time")
            self.catchup[source].observe(e, p["t"])
        if (
            e is not None
            and not catchup
            and (
                self.calls.get(e) != (source, p["t"])
                or e in self.closed
                or self.end is not None
            )
        ):
            raise RunExportError("network record outside its execution")
        denied = p.get("outcome") == "denied"
        if key is None and not denied:
            raise RunExportError("network request without a route")
        identity = (source, e, key)
        previous = self.pending.pop(n, None)
        if previous and previous[:3] != identity:
            raise RunExportError("network request changed identity")
        intent = phase == "intent" or (previous is not None and len(previous) == 4)
        mode = p.get("source_mode")
        repeated = catchup or (
            e is not None
            and "/retry-" in e
            and mode == "recorded"
            and p.get("source_execution") is not None
        )
        outside = (
            e is None
            and p["t"] is None
            and (denied or mode == "recorded" and p.get("source_execution") is not None)
        )
        self.grants.add(
            RouteUse(
                source,
                key,
                e is not None,
                outside,
                mode,
                denied,
                intent,
                repeated,
                p.get("authority"),
                p.get("credential"),
                p.get("outcome") == "mediator_lost",
            )
        )
        if phase == "segment":
            self.streams.setdefault(n, ReplyStream(p)).add(p)
            self.pending[n] = previous or identity
            return
        live = mode == "live"
        if (
            mode not in ("live", "recorded", "cached")
            or live
            and (p["source_execution"] is not None or catchup and not denied)
        ):
            raise RunExportError("invalid network source mode")
        request = identity + (
            Sha256Digest.from_bytes(
                canonical_bytes(
                    [
                        p[k]
                        for k in (
                            "request",
                            "authority",
                            "credential",
                            "source_mode",
                            "source_execution",
                        )
                    ]
                    + [p["wall"][0]]
                )
            ),
        )
        if phase == "intent":
            if previous or not live or source in self.catchup:
                raise RunExportError("invalid network intent")
            self.pending[n] = request
        elif phase == "settled":
            selected = self.recording_selections.get(n)
            entry = p.get("recording_entry")
            if selected is not None:
                if (selected.execution, selected.route, selected.entry) != (
                    e,
                    key,
                    entry,
                ):
                    raise RunExportError(
                        "network settlement differs from recording selection"
                    )
                selected.interval = charged_interval(p)
                selected.mode = mode
                selected.digest = p["request"]["digest"]
                selected.match = p["request"].get("match")
            elif entry is not None:
                raise RunExportError("network settlement has no recording selection")
            stream = self.streams.pop(n, None)
            check_stream(
                stream,
                p,
                self.index.source if self.index is not None else None,
                full=self.full,
            )
            lost = p["outcome"] == "mediator_lost"
            valid_loss = (
                p["resolved"] is False and (intent or stream)
                if live
                else p.get("recording_entry") is not None
            )
            if intent and (previous != request or denied) or lost and not valid_loss:
                raise RunExportError("network settlement differs from intent")
            self.settled.add(n)
        else:
            raise RunExportError("unknown network phase")


class PayloadTally:
    """Message payloads saved in full and withheld as digests in one journal.

    It lists the checkpoints published by `run.checkpoint_published`.
    The attempt metadata owns a derived run's starting checkpoint."""

    __slots__ = (
        "observations",
        "ended",
        "first",
        "host_logs",
        "message_gaps",
        "publications",
        "published",
        "saved",
        "saved_messages",
    )

    def __init__(self, index: CommitIndex | None = None) -> None:
        self.observations = JournalFacts(index)
        self.first: tuple[str, object] | None = None
        """`(record type, payload)` of the stream's first record."""
        self.ended: object | None = None
        """Payload of the stream's last `run.attempt_ended` record."""
        self.publications: list[tuple[int, object]] = []
        """`(journal sequence, payload)` of each `run.checkpoint_published`."""
        self.saved = 0
        self.saved_messages = 0
        self.message_gaps = 0
        self.host_logs = 0
        """Failure records that own a stored host log (private data)."""
        self.published: list[tuple[int, str, CitedObjectReference]] = []
        """`(journal sequence, name, checkpoint document)` of each checkpoint."""

    def _add_outputs(self, payload: object) -> None:
        """Count the messages one commit saved or withheld."""
        result = payload.get("result") if isinstance(payload, FrozenMap) else None
        outputs = result.get("outputs") if isinstance(result, FrozenMap) else None
        if not isinstance(outputs, tuple):
            return
        self.saved += 1
        for output in outputs:
            if isinstance(output, FrozenMap) and "value_digest" in output:
                self.message_gaps += 1
            else:
                self.saved_messages += 1

    def add(self, record_type: str, payload: object, sequence: int) -> None:
        """Count one exported record and the messages it carries."""
        if self.ended is not None or (record_type == ATTEMPT_STARTED and sequence != 1):
            self.observations.misplaced_boundary = True
        if isinstance(payload, Mapping):
            try:
                self.observations.observe(record_type, payload)
            except (
                KeyError,
                ValueError,
                TypeError,
                AttributeError,
                IndexError,
            ) as error:
                raise RunExportError(
                    f"invalid {record_type} at {sequence}: {error}"
                ) from error
        if self.first is None:
            self.first = (record_type, payload)
        if record_type == ATTEMPT_ENDED:
            self.ended = payload
        if record_type == CHECKPOINT_PUBLISHED:
            self.publications.append((sequence, payload))
        if record_type == COMMIT:
            self._add_outputs(payload)
        if record_type == FAILURE and has_host_log(payload):
            self.host_logs += 1
        if record_type == CHECKPOINT_PUBLISHED and isinstance(payload, FrozenMap):
            name, document = payload.get("name"), payload.get("checkpoint")
            if isinstance(name, str) and isinstance(document, FrozenMap):
                self.published.append(
                    (sequence, name, parse_cited_object(dict(document.items())))
                )


def has_host_log(payload: object) -> bool:
    """Whether a `run.failed` payload owns a stored host log."""
    return isinstance(payload, (FrozenMap, dict)) and payload.get("log") is not None


TERMINAL_STATES = frozenset({"stopped", "failed", "succeeded"})


@dataclass(frozen=True, slots=True)
class RunFacts:
    """Facts of one exported run that its completeness claims derive from.

    Attributes:
        attempt_states: Recorded state of every attempt.
        attempt_streams: Journal streams of the run's attempts.
        bindings: `(kind, identity, payload)` of every run and attempt record.
        current_cuts: Exported cut of every journal stream.
        checkpoints: `(name, stream, publication sequence, restorable)` of every
            checkpoint the run's journals publish.
        tallies: Message payload tally per journal stream.
        lock_facts: Locked recording facts per lock object.
    """

    run_id: str
    attempt_states: tuple[object, ...]
    attempt_streams: frozenset[str]
    bindings: tuple[tuple[str, str, object], ...]
    current_cuts: dict[str, int]
    checkpoints: tuple[tuple[str, str, int, bool], ...]
    tallies: dict[str, PayloadTally]
    lock_facts: dict[str, LockFacts]

    @classmethod
    def of(
        cls,
        run_id: str,
        bindings: tuple[tuple[str, str, object], ...],
        cuts: dict[str, int],
        tallies: dict[str, PayloadTally],
        lock_facts: dict[str, LockFacts],
        read: Callable[[CitedObjectReference], bytes],
    ) -> RunFacts:
        """Facts of one run, from its records, journal cuts and tallies."""
        return cls(
            run_id,
            *_attempts(bindings),
            bindings,
            cuts,
            tuple(_journal_checkpoints(bindings, tallies, read)),
            tallies,
            lock_facts,
        )


def _journal_checkpoints(
    bindings: tuple[tuple[str, str, object], ...],
    tallies: Mapping[str, PayloadTally],
    read: Callable[[CitedObjectReference], bytes],
) -> Iterator[tuple[str, str, int, bool]]:
    """The checkpoints that the journals publish or start from (S7 7.11).

    A checkpoint is `(name, stream, publication sequence, restorable)`; a derived
    run's starting checkpoint has sequence 0. It is
    at the cut of its stream when its publication is the stream's last record,
    and restorable when every instance's capture is an author snapshot: a
    component without one is recovered only by catch-up inside its own run, so
    restore and derive refuse such a checkpoint.
    """

    def restorable(ref: CitedObjectReference) -> bool:
        document = require_canonical_json(read(ref))
        components = document.get("components") if isinstance(document, dict) else None
        return isinstance(components, dict) and all(
            isinstance(capture, dict) and capture.get("capture") == "author"
            for capture in components.values()
        )

    for kind, identity, payload in bindings:
        if kind != "attempt" or not isinstance(payload, Mapping):
            continue
        start = payload.get("start")
        if isinstance(start, Mapping) and start.get("kind") == "derived":
            name, checkpoint = start.get("name"), start.get("checkpoint")
            if isinstance(name, str) and isinstance(checkpoint, Mapping):
                ref = parse_cited_object(dict(checkpoint))
                yield name, f"journal:{identity}", 0, restorable(ref)
    for stream_id, tally in sorted(tallies.items()):
        for sequence, name, cited_object in tally.published:
            yield name, stream_id, sequence, restorable(cited_object)


def _attempts(
    bindings: tuple[tuple[str, str, object], ...],
) -> tuple[tuple[object, ...], frozenset[str]]:
    states: list[object] = []
    streams: set[str] = set()
    for kind, identity, payload in bindings:
        if kind != "attempt" or not isinstance(payload, (dict, FrozenMap)):
            continue
        states.append(payload.get("state"))
        streams.add(f"journal:{identity}")
    return tuple(states), frozenset(streams)


def completeness_of(runs: tuple[RunFacts, ...], external: bool) -> FrozenMap:
    """Completeness classification of the exported runs, with their payload coverage."""
    terminal = bool(runs) and all(
        bool(run.attempt_states)
        and all(value in TERMINAL_STATES for value in run.attempt_states)
        for run in runs
    )
    coverage: list[FrozenMap] = []
    payload_streams: list[FrozenMap] = []
    for run in runs:
        relevant = tuple(sorted(run.attempt_streams or set(run.current_cuts)))
        _, streams = _payload_coverage(
            relevant, run.tallies, _stream_lock_locators(run.bindings), run.lock_facts
        )
        payload_streams.extend(
            FrozenMap({"run_id": run.run_id, **dict(value.items())})
            for value in streams
        )
        for stream_id in relevant:
            cut = run.current_cuts.get(stream_id, 0)
            candidates = tuple(
                value
                for value in run.checkpoints
                if value[1] == stream_id and value[2] == cut
            )
            coverage.append(
                FrozenMap(
                    {
                        "run_id": run.run_id,
                        "stream_id": stream_id,
                        "journal_cut": cut,
                        "checkpoint_ids": tuple(
                            sorted(value[0] for value in candidates)
                        ),
                        "checkpoint_at_current_cut": bool(candidates),
                        "reproducible_at_current_cut": any(
                            value[3] for value in candidates
                        ),
                    }
                )
            )
    summary = _coverage_summary(payload_streams)
    checkpoint_at_cut = bool(coverage) and all(
        bool(value["checkpoint_at_current_cut"]) for value in coverage
    )
    reproducible = bool(coverage) and all(
        bool(value["reproducible_at_current_cut"]) for value in coverage
    )
    absent: list[str] = []
    if not terminal:
        absent.append("terminal-outcome")
    if not checkpoint_at_cut:
        absent.append("checkpoint-at-current-cut")
    if not runs or any(not any(value[3] for value in run.checkpoints) for run in runs):
        absent.append("restorable-checkpoint")
    if external:
        absent.append("embedded-external-objects")
    if summary != "full":
        absent.append("complete-causal-payloads")
    return FrozenMap(
        {
            "classification": (
                "terminal_evidence"
                if terminal
                else "checkpoint_boundary"
                if checkpoint_at_cut
                else "partial_capture"
            ),
            "causal_payloads_complete_through_exported_cut": summary == "full",
            "payload_coverage": summary,
            "payload_coverage_streams": tuple(payload_streams),
            "terminal_outcome_present": terminal,
            "checkpoint_at_current_cut": checkpoint_at_cut,
            "reproducible_at_current_cut": reproducible,
            "current_cut_coverage": tuple(coverage),
            "missing_or_nonreproducible_streams": tuple(
                FrozenMap({"run_id": value["run_id"], "stream_id": value["stream_id"]})
                for value in coverage
                if not value["checkpoint_at_current_cut"]
                or not value["reproducible_at_current_cut"]
            ),
            "absent_or_external": tuple(sorted(set(absent))),
        }
    )


def _coverage_summary(streams: list[FrozenMap]) -> str:
    kinds = {cast(str, value["coverage"]) for value in streams}
    if kinds == {"full"}:
        return "full"
    if kinds and kinds <= {"full", "unknown"}:
        return "unknown"
    if any(cast(int, value["saved_messages"]) for value in streams):
        return "partial"
    return "none"


LOCK_MEDIA = "application/vnd.awere.lock+json"
"""The media type of a contract 1.0 lock (`awere.attempt.store.LOCK_MEDIA`)."""


def lock_projection(
    data: bytes, media_type: str | None
) -> tuple[dict[str, object], LockFacts]:
    """The archived projection of a run lock and its recording facts.

    Every stream is recorded with fidelity `exact` (S3), so a
    lock declares no approximate stream.
    """
    if media_type != LOCK_MEDIA:
        raise RunExportError(
            "a run lock is not a contract 1.0 lock; export a run with a contract 1.0 lock"
        )
    from awere.lock.lock import Lock

    lock = Lock.from_document(cast(JsonValue, require_canonical_json(data)))
    projection: dict[str, object] = {
        "content_digest": lock.digest,
        "instances": tuple(sorted(lock.instances)),
        "dynamic_groups": tuple(p.id for p in lock.dynamic_instances),
        "recording": {"messages": lock.recording_messages},
    }
    return projection, (MessageLevel(lock.recording_messages).value, ())


def lock_schema_digests(data: bytes, into: dict[str, str]) -> None:
    """Add the schemas a lock names that a run export carries (all but the built-ins)
    to `into`, by `id@major.minor`; one key never names two digests."""
    from awere.lock.lock import Lock
    from awere.schemas.pool import carried_schemas

    lock = Lock.from_document(cast(JsonValue, require_canonical_json(data)))
    for key, digest in carried_schemas(lock.schemas).items():
        if into.setdefault(key, digest) != digest:
            raise RunExportError(f"the run's locks name two documents for schema {key}")


def _stream_lock_locators(
    metadata: tuple[tuple[str, str, object], ...],
) -> dict[str, str]:
    """Bind attempt journal streams to the exact lock of their recorded attempt.

    An attempt records the lock it ran under; a restore with a change set runs
    under another lock than its run's first attempt.
    """
    bound: dict[str, str] = {}
    for kind, identity, payload in metadata:
        if kind != "attempt" or not isinstance(payload, (dict, FrozenMap)):
            continue
        lock = payload.get("lock")
        locator = lock.get("locator") if isinstance(lock, (dict, FrozenMap)) else None
        if isinstance(locator, str):
            bound[f"journal:{identity}"] = locator
    return bound


def _payload_coverage(
    relevant_ids: tuple[str, ...],
    tallies: dict[str, PayloadTally],
    stream_locks: dict[str, str],
    lock_facts: dict[str, LockFacts],
) -> tuple[str, tuple[FrozenMap, ...]]:
    """Derive run export and per-stream payload coverage from exported records.

    Stream coverage is ``full`` when every exported message carries its payload
    and the bound lock is known, and ``unknown`` without a bound lock. Messages
    recorded as digests make it ``partial``, or ``none`` when no payload is saved.
    """
    streams: list[FrozenMap] = []
    for stream_id in relevant_ids:
        tally = tallies.get(stream_id, PayloadTally())
        locator = stream_locks.get(stream_id)
        facts = lock_facts.get(locator) if locator is not None else None
        level, approximate = facts if facts is not None else (None, ())
        if tally.message_gaps == 0:
            coverage = "full" if facts is not None else "unknown"
        else:
            coverage = "partial" if tally.saved_messages else "none"
        streams.append(
            FrozenMap(
                {
                    "stream_id": stream_id,
                    "message_level": level,
                    "approximate_streams": approximate,
                    "saved_causal_records": tally.saved,
                    "saved_messages": tally.saved_messages,
                    "message_gaps": tally.message_gaps,
                    "coverage": coverage,
                }
            )
        )
    kinds = {cast(str, value["coverage"]) for value in streams}
    if kinds == {"full"}:
        summary = "full"
    elif kinds and kinds <= {"full", "unknown"}:
        summary = "unknown"
    elif any(cast(int, value["saved_messages"]) for value in streams):
        summary = "partial"
    else:
        summary = "none"
    return summary, tuple(streams)


def verify_lock_objects(
    archive: Members,
    infos: Mapping[str, zipfile.ZipInfo],
    content: dict[str, object],
    schemas: dict[str, str] | None = None,
) -> dict[str, LockFacts]:
    """Verify the run's locks; add the schemas they name to `schemas`."""
    seen: set[str] = set()
    facts: dict[str, LockFacts] = {}
    for raw in require_sequence(content["run_locks"], "run locks"):
        value = exact_object(
            raw,
            {
                "object",
                "content_digest",
                "instances",
                "dynamic_groups",
                "recording",
            },
            "run lock projection",
        )
        cited_object = parse_cited_object(value["object"])
        if cited_object.media_type != LOCK_MEDIA or cited_object.locator in seen:
            raise RunExportError("run lock object identity is invalid or reused")
        seen.add(cited_object.locator)
        data = read_structural_object(archive, infos, cited_object)
        projection, lock_facts = lock_projection(data, cited_object.media_type)
        expected = {key: item for key, item in value.items() if key != "object"}
        if canonical_bytes(projection) != canonical_bytes(expected):
            raise RunExportError("run lock projection differs from exact bytes")
        facts[cited_object.locator] = lock_facts
        if schemas is not None:
            lock_schema_digests(data, schemas)
    return facts
