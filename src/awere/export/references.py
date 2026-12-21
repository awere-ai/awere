"""Run export cross-references: the records of one run must agree.

Construction and verification gather the same `RunFacts` per run and check them with
one function. The records of a run reference each other (S7 7.3.3, 7.3.5, 7.11): an
attempt record names its journal stream and its start, which the stream's first record
repeats; a terminal attempt state is backed by the stream's last record; a published
checkpoint is named by its journal record and by the document it owns; a derived run's
origin names the starting checkpoint of its first attempt, which is the derive-written
document that attempt names. Archives cannot be made
forgery-proof without signatures, but they can be made consistent: a store or run export
whose records contradict each other is refused.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, cast

from awere.attempt.changes import change_state
from awere.attempt.checkpoints import Checkpoint, checkpoint_state
from awere.attempt.fold import state_digest
from awere.attempt.recordings import check_recording_selections
from awere.attempt.replay_checks import Commits, check_destination
from awere.attempt.specdoc import spec_from_document
from awere.base.canonical import JsonValue, canonical_bytes, require_canonical_json
from awere.base.versions import check_version
from awere.export.completeness import (
    ATTEMPT_STARTED,
    TERMINAL_STATES,
    JournalFacts,
    PayloadTally,
    RunFacts,
)
from awere.export.run_export import RunExportError
from awere.lock.lock import Lock
from awere.storage.core.codec import parse_cited_object
from awere.values.common import CitedObjectReference, Sha256Digest

_STREAMLESS_STATES = frozenset({"starting", "interrupted"})
"""The states an attempt can have without a journal stream."""
_ORIGIN_FIELDS = frozenset(
    {
        "format",
        "version",
        "source_checkpoint",
        "source_run_id",
        "source_lock_digest",
        "cut",
        "change_set",
        "source_export_root",
        "start_checkpoint",
    }
)


def _plain(value: object) -> object:
    """A frozen portable value as plain dicts and lists."""
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _same(left: object, right: object) -> bool:
    return canonical_bytes(_plain(left)) == canonical_bytes(_plain(right))


def check_run_references(
    facts: RunFacts,
    origin: object,
    lock_objects: set[tuple[str, str]],
    read: Callable[[CitedObjectReference], bytes],
) -> None:
    """Refuse a run whose records contradict each other.

    Args:
        facts: The run's records, journal tallies and cuts.
        origin: The run's origin record, or `None` for a fresh run.
        lock_objects: `(content digest, locator)` of every lock the run owns.
        read: Reads an owned object (a checkpoint document).

    Raises:
        Exception: Built by `RunExportError` for the first contradiction.
    """
    attempts: list[tuple[str, dict[str, object]]] = []
    run: dict[str, Any] = {}
    total = previous = 0
    for kind, identity, payload in facts.bindings:
        if kind == "run":
            record = _plain(payload)
            if not isinstance(record, dict):
                raise RunExportError("the run record is not an object")
            _check_run_record(record)
            run = record
        if kind != "attempt":
            continue
        plain = _plain(payload)
        if not isinstance(plain, dict):
            raise RunExportError("an attempt record is not an object")
        attempts.append((identity, plain))
    attempts.sort(key=lambda item: _number(RunExportError, item[1]))
    streams = set(facts.current_cuts)
    expected_streams: set[str] = set()
    published: set[str] = set()
    commits: Commits = {}
    wanted = {
        execution
        for tally in facts.tallies.values()
        for _, repeated in tally.observations.repetitions
        for execution in repeated.executions()
    }
    for position, (identity, attempt) in enumerate(attempts, start=1):
        if (
            identity != f"{facts.run_id}:attempt-{position}"
            or _number(RunExportError, attempt) != position
            or attempt.get("run_id") != facts.run_id
            or attempt.get("journal_stream_id") != f"journal:{identity}"
        ):
            raise RunExportError(
                "attempt records are not RUN:attempt-1 to RUN:attempt-N of the run"
            )
        previous = total
        stream = f"journal:{identity}"
        expected_streams.add(stream)
        try:
            _check_attempt(
                facts,
                identity,
                attempt,
                stream,
                lock_objects,
                read,
                rerun=run.get("rerun_of") is not None,
            )
            start = cast(dict[str, Any], attempt["start"])
            if start["kind"] == "restored":
                if start["content_digest"] not in published:
                    raise RunExportError("restore has no earlier checkpoint")
            elif position != 1 or start["kind"] not in ("fresh", "derived"):
                raise RunExportError(
                    "only the first attempt can start fresh or derived"
                )
            if start["kind"] == "derived":
                _check_derived_start(
                    facts,
                    identity,
                    start,
                    cast(dict[str, str], attempt["lock"])["digest"],
                    read,
                )
                published.add(start["content_digest"])
            tally = facts.tallies.get(stream)
            if tally:
                tally.observations.check_repetitions(commits, wanted)
                published.update(
                    ref.digest
                    for _, _, ref in tally.published
                    if ref.digest is not None
                )
            if position == 1:
                if not _same(attempt["lock"], run["lock"]):
                    raise RunExportError("run lock differs from first attempt")
                if tally and tally.first:
                    first = cast(Mapping[str, Any], tally.first[1])
                    if any(
                        first[key] != run[key]
                        for key in ("framework_version", "framework_digest")
                    ):
                        raise RunExportError("framework differs from first attempt")
            if attempt["state"] in TERMINAL_STATES:
                total += facts.tallies[stream].observations.retries
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as error:
            raise RunExportError(f"invalid attempt {identity}: {error}") from error
    # The latest terminal attempt and the run summary commit separately.
    count = run.get("retried_executions")
    if type(count) is not int or count not in (previous, total):
        raise RunExportError("run retry total differs from finalized attempts")
    _check_retry_tags(run, count)
    if not streams <= expected_streams:
        raise RunExportError("a journal stream belongs to no attempt of the run")
    _check_origin(origin, attempts, read)


def _check_run_record(record: dict[str, object]) -> None:
    """Validate the run record's framework digest and rerun origin."""
    try:
        Sha256Digest(cast(str, record["framework_digest"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise RunExportError(
            "exported run record has no valid framework digest"
        ) from exc
    rerun = record.get("rerun_of")
    if rerun is None:
        return
    if record.get("origin") is not None:
        raise RunExportError("an exported run is derived or a rerun, not both")
    try:
        found = _plain(rerun)
        if not isinstance(found, dict) or set(found) != {"run_id", "lock_digest"}:
            raise ValueError("members")
        Sha256Digest(cast(str, found["lock_digest"]))
        if not isinstance(found["run_id"], str):
            raise ValueError("run id")
    except (TypeError, ValueError) as exc:
        raise RunExportError("exported run record rerun_of is malformed") from exc


def _number(error: Callable[[str], Exception], attempt: dict[str, object]) -> int:
    number = attempt.get("number")
    if type(number) is not int:
        raise error("an attempt record has no number")
    return number


def _check_attempt(
    facts: RunFacts,
    identity: str,
    attempt: dict[str, object],
    stream: str,
    lock_objects: set[tuple[str, str]],
    read: Callable[[CitedObjectReference], bytes],
    *,
    rerun: bool,
) -> None:
    state = attempt.get("state")
    tally = facts.tallies.get(stream)
    if tally is None or tally.first is None:
        if state not in _STREAMLESS_STATES:
            raise RunExportError(
                f"attempt {identity} is {state!r} but has no journal; only a starting or "
                "interrupted attempt has none"
            )
        _check_conditions(
            _check_spec_lock(identity, attempt, read),
            attempt,
            None,
            JournalFacts(),
            read,
            rerun=rerun,
        )
        return
    first_type, first = tally.first
    started = _plain(first)
    if first_type != ATTEMPT_STARTED or not isinstance(started, dict):
        raise RunExportError(
            f"the journal of attempt {identity} does not start with its start"
        )
    digest = started.get("framework_digest")
    try:
        Sha256Digest(cast(str, digest))
    except (TypeError, ValueError) as exc:
        raise RunExportError(
            f"the start of attempt {identity} has no valid framework digest"
        ) from exc
    lock = attempt.get("lock")
    locator = lock.get("locator") if isinstance(lock, dict) else None
    if (
        started.get("run_id") != facts.run_id
        or started.get("attempt") != identity
        or not _same(started.get("start"), attempt.get("start"))
        or not isinstance(lock, dict)
        or started.get("lock_digest") != lock.get("digest")
        or (started.get("lock_digest"), locator) not in lock_objects
    ):
        raise RunExportError(
            f"the start of attempt {identity} differs between its record and its journal"
        )
    planned = _check_spec_lock(identity, attempt, read)
    _check_conditions(planned, attempt, started, tally.observations, read, rerun=rerun)
    _check_terminal(identity, attempt, tally)
    for sequence, payload in tally.publications:
        _check_publication(facts, identity, sequence, payload, read)


def _check_retry_tags(record: Mapping[str, Any], count: int) -> None:
    tags = record.get("tags")
    expected = [f"includes {count} retried executions"] if count else []
    if (
        not isinstance(tags, list)
        or [
            t
            for t in tags
            if isinstance(t, str)
            and t.startswith("includes ")
            and t.endswith(" retried executions")
        ]
        != expected
    ):
        raise RunExportError("retry tag differs from journal count")


def _check_terminal(
    identity: str, attempt: dict[str, Any], tally: PayloadTally
) -> None:
    observed = tally.observations
    if observed.misplaced_boundary:
        raise RunExportError("misplaced attempt boundary")
    end = observed.end
    final = _plain(tally.ended)
    if final is not None:
        if not isinstance(final, dict):
            raise RunExportError("invalid attempt end")
        _check_retry_tags(final, observed.retries)
        condition = None
        violations: object = {}
        if end is None:
            if (
                observed.initialized
                or attempt["start"]["kind"] != "fresh"
                or final.get("state") not in ("failed", "stopped")
            ):
                raise RunExportError(f"attempt {identity} has no run end")
        else:
            condition = end["ends"][0]["condition"]
            violations = end["violations"]
            state = {"failure": "failed", "user_stop": "stopped"}.get(
                condition, "succeeded"
            )
            if final.get("state") != state:
                raise RunExportError(
                    f"attempt {identity} contradicts its end condition"
                )
        if (
            final["condition"] != condition
            or final.get("checkpoint") is not None
            and (
                final.get("state") != "failed"
                or final["checkpoint"] not in observed.boundaries
            )
            or final.get("not_deterministic") != sorted(observed.diverged)
            or not _same(final.get("violations"), violations)
            or not _same(final.get("retried"), observed.retries)
        ):
            raise RunExportError(f"attempt {identity} contradicts its journal")
    if attempt.get("state") in TERMINAL_STATES and (
        not isinstance(final, dict)
        or attempt.get("not_deterministic", []) != sorted(observed.diverged)
        or not _same(attempt["end"], end)
        or any(
            not _same(attempt[k], final[k])
            for k in ("state", "violations", "retried", "tags")
        )
    ):
        raise RunExportError(
            f"attempt {identity} differs from its final journal record"
        )


def _check_conditions(
    lock: Lock,
    attempt: dict[str, Any],
    started: dict[str, Any] | None,
    observed: JournalFacts,
    read: Callable[[CitedObjectReference], bytes],
    *,
    rerun: bool,
) -> None:
    """Compare recorded facts with the selected attempt's lock (S7B 7B.9.1)."""
    versions = {
        name: dict(
            package_digest=row.component.package_digest, manifest=row.component.manifest
        )
        for name, row in lock.instances.items()
    }
    expected = dict(
        component_versions=versions,
        sources=dict.fromkeys(versions, "live"),
        durability=lock.durability,
        failure_preset=lock.failure_preset,
    )
    if attempt["recording"]["messages"] != lock.recording_messages or any(
        not _same(attempt[k], v) for k, v in expected.items()
    ):
        raise RunExportError("attempt conditions differ from the lock")
    network = cast(Mapping[str, Any], lock.network)
    routes = network.get("routes", {})
    choices = attempt.get("route_sources", {})
    if choices.keys() != {k for k, r in routes.items() if r["target"] != "deny"}:
        raise RunExportError("route sources differ from the lock")
    for key, choice in choices.items():
        route = routes[key]
        target = route["target"]
        mode = (
            "recorded"
            if "recording" in route
            or isinstance(target, Mapping)
            and "recording" in target
            else "cached"
            if "cache" in route
            else "live"
        )
        options = [dict(mode=mode)]
        if choice not in options:
            raise RunExportError("source mode differs from route")
    checkpoint = None
    initial = set(versions)
    start = attempt["start"]
    if start["kind"] == "fresh" and attempt["change_set"]:
        raise RunExportError("a fresh attempt has changes")
    if start["kind"] != "fresh":
        ref = parse_cited_object(start["checkpoint"])
        checkpoint = cast(dict[str, Any], require_canonical_json(read(ref)))
        if (
            ref.digest != start["content_digest"]
            or start["name"] != checkpoint["name"]
            or (
                started is not None
                and checkpoint["state_digest"] != started["state_digest"]
            )
        ):
            raise RunExportError("attempt differs from its starting checkpoint")
        initial.update(
            name
            for name, component in checkpoint["cut"]["components"].items()
            if component["status"] != "removed"
        )
    if started is None:
        return
    expected.update(
        recording=attempt["recording"],
        engineering=attempt["engineering"],
        views=attempt.get("views", "all"),
        substitution_checks=attempt.get("substitution_checks", {}),
        acknowledged_effects=attempt.get("effects", {}).get("acknowledged", []),
    )
    if any(not _same(started[k], v) for k, v in expected.items()):
        raise RunExportError("attempt conditions differ from the journal start")
    groups = {g.id: g for g in lock.dynamic_instances}
    uses = {**lock.instances, **groups}
    containment = started["containment"]
    levels = containment["instances"]
    if (
        not isinstance(levels, dict)
        or levels.keys() != uses.keys()
        or len(uses) != len(versions) + len(lock.dynamic_instances)
    ):
        raise RunExportError("containment differs from locked instances and groups")
    if (
        any(row.network for row in uses.values())
        and containment["network"]["route"] != "proxy"
    ):
        raise RunExportError("missing network proxy")
    for name, row in uses.items():
        level = "peer" if row.launch.launcher == "peer" else row.isolation
        info = levels[name]
        if (
            info["level"] != level
            or row.launch.package_digest != row.component.package_digest
        ):
            raise RunExportError(f"containment or launch differs from lock for {name}")
        count = row.launch.gpu if level == "L2" else 0
        if len(info.get("devices", [])) != count:
            raise RunExportError(f"device grant differs from lock for {name}")
        if level == "L2":
            Sha256Digest(info["image"])
            Sha256Digest(info["profile"])
            Sha256Digest(containment["probes"]["suite"])
            if not containment["backends"][info["backend"]] or containment["probes"][
                "profile_results"
            ][info["profile"]] not in ("passed", "failed"):
                raise RunExportError(f"incomplete L2 evidence for {name}")
    if not observed.hosts <= initial:
        raise RunExportError("host outside its instance lifetime")
    full = lock.recording_messages == "full"
    if full and observed.result_mismatch:
        raise RunExportError("result digest differs from full result")
    for name, port, digest in observed.ports:
        declaration = lock.instances.get(name) or groups[name.rpartition("-")[0]]
        kind = (declaration.port_kinds or {}).get(port)
        if digest == (
            full or kind in ("dynamic_instance_request", "dynamic_instance_reply")
        ):
            raise RunExportError("output differs from recording level")
    if observed.recording_selections:
        positions = {}
        if checkpoint is not None:
            state = require_canonical_json(
                read(parse_cited_object(checkpoint["framework_state"]))
            )
            positions = checkpoint_state(state).get("recording_positions", {})
        check_recording_selections(
            routes, observed.recording_selections.values(), positions, read
        )
    packages = network.get("packages", {})
    observed.retry_checks.check_lock(lock)
    for use in observed.grants:
        source, key = use.source, use.key
        if source in packages:
            if use.execution:
                raise RunExportError("package request inside execution")
            granted = packages[source].get("network", [])
        else:
            if not use.execution and (
                not use.outside
                or not use.denied
                and start["kind"] == "fresh"
                and not use.repeated
            ):
                raise RunExportError("network request outside execution")
            granted = (
                lock.instances.get(source) or groups[source.rpartition("-")[0]]
            ).network
        if key is None:
            continue
        target = routes[key]["target"]
        if key not in granted or target == "deny" and not use.denied:
            raise RunExportError("network request outside its grant")
        package = isinstance(target, Mapping) and "package" in target
        if use.intent and package:
            raise RunExportError("package target has a live intent")
        if use.mode is None:
            if not use.intent and not package:
                raise RunExportError("network segment without matching intent")
            continue
        if use.denied:
            continue
        if use.mode == "live":
            check_destination(
                lock, source, key, use.authority, use.credential, lost=use.lost
            )
        if not use.repeated and (use.execution or source in packages):
            choice = choices[key]
            if use.mode != choice["mode"] and (choice["mode"], use.mode) != (
                "cached",
                "live",
            ):
                raise RunExportError("network source mode differs from attempt")
        if use.mode == "live" and not package and not use.intent:
            raise RunExportError(
                "settlement of a request sent upstream has no preceding intent"
            )


def _check_publication(
    facts: RunFacts,
    attempt: str,
    sequence: int,
    payload: object,
    read: Callable[[CitedObjectReference], bytes],
) -> None:
    """A published checkpoint is the document it owns (S7 7.3.5, 7.11)."""
    record = _plain(payload)
    if not isinstance(record, dict):
        raise RunExportError("a checkpoint publication is not an object")
    try:
        cited_object = parse_cited_object(record["checkpoint"])
        document = require_canonical_json(read(cited_object))
    except (KeyError, TypeError, ValueError) as exc:
        raise RunExportError(
            f"a published checkpoint of {attempt} is not readable"
        ) from exc
    if not isinstance(document, dict):
        raise RunExportError("a published checkpoint is not an object")
    journal = document.get("journal")
    if (
        record.get("content_digest") != cited_object.digest
        or record.get("name") != document.get("name")
        or record.get("kind") != document.get("kind")
        or not _same(record.get("cut"), document.get("cut"))
        or record.get("excluded") != [c["execution"] for c in document["excluded"]]
        or record.get("state_digest") != document.get("state_digest")
        or document.get("run_id") != facts.run_id
        or document.get("attempt_id") != attempt
        or not isinstance(journal, dict)
        or journal.get("attempt") != attempt
        or type(journal.get("sequence")) is not int
        or not 0 <= cast(int, journal["sequence"]) < sequence
    ):
        raise RunExportError(
            f"checkpoint {record.get('name')!r} published by {attempt} at record "
            f"{sequence} differs from the document it owns"
        )


def _check_spec_lock(
    identity: str,
    attempt: dict[str, object],
    read: Callable[[CitedObjectReference], bytes],
) -> Lock:
    """The attempt's scheduling spec is the function of its lock (S7B 7B.8.1, S7
    7.8.4); export verification checks it for the current lock."""
    from awere.attempt.lockspec import check_spec_lock

    try:
        lock = Lock.from_document(
            cast(
                JsonValue,
                require_canonical_json(read(parse_cited_object(attempt["lock"]))),
            )
        )
        spec_from_document(attempt["spec"])
        check_spec_lock(cast(dict[str, object], attempt["spec"]), lock)
        return lock
    except (KeyError, TypeError, ValueError) as error:
        raise RunExportError(
            f"the scheduling spec of attempt {identity} does not follow from its lock:"
            f" {error}"
        ) from error


def _check_derived_start(
    facts: RunFacts,
    attempt: str,
    start: dict[str, object],
    lock_digest: object,
    read: Callable[[CitedObjectReference], bytes],
) -> None:
    """A derived run's starting checkpoint is the document its attempt names: written
    by the derive for this run and attempt, under the attempt's lock (S7 7.3.5)."""
    try:
        cited_object = parse_cited_object(start["checkpoint"])
        document = require_canonical_json(read(cited_object))
    except (KeyError, TypeError, ValueError) as exc:
        raise RunExportError(
            f"the starting checkpoint of {attempt} is not readable"
        ) from exc
    if (
        not isinstance(document, dict)
        or start.get("content_digest") != cited_object.digest
        or document.get("kind") != "derived_start"
        or start.get("name") != document.get("name")
        or document.get("run_id") != facts.run_id
        or document.get("attempt_id") != attempt
        or document.get("lock_digest") != lock_digest
    ):
        raise RunExportError(
            f"the starting checkpoint {start.get('name')!r} of {attempt} differs from "
            "the document it names"
        )


def check_origin_shape(origin: object) -> dict[str, Any]:
    """The origin record of a derived run, which must have exactly its fields (S7 7.3.5)."""
    record = _plain(origin)
    check_version(record, "awere.origin", RunExportError, highest=1)
    assert isinstance(record, dict)
    fields = _ORIGIN_FIELDS | {"source_checkpoint_object"}
    if set(record) != fields:
        raise RunExportError("exported run origin fields are not exact")
    start = record["start_checkpoint"]
    try:
        source = parse_cited_object(record["source_checkpoint_object"])
        if source.digest != record["source_checkpoint"]:
            raise ValueError("source checkpoint digest")
        for name in ("source_checkpoint", "source_lock_digest"):
            Sha256Digest(cast(str, record[name]))
        if record["source_export_root"] is not None:
            Sha256Digest(cast(str, record["source_export_root"]))
        if not isinstance(start, dict) or set(start) != {"content_digest", "name"}:
            raise ValueError("start checkpoint")
        Sha256Digest(cast(str, start["content_digest"]))
        if (
            not isinstance(record["source_run_id"], str)
            or not isinstance(start["name"], str)
            or not isinstance(record["cut"], dict)
            or not isinstance(record["change_set"], list)
        ):
            raise ValueError("origin types")
    except (TypeError, ValueError) as exc:
        raise RunExportError("exported run origin is malformed") from exc
    return record


def _check_origin(
    origin: object,
    attempts: list[tuple[str, dict[str, object]]],
    read: Callable[[CitedObjectReference], bytes],
) -> None:
    """A derived run's origin names its first attempt's starting checkpoint."""
    first = attempts[0][1].get("start") if attempts else None
    kinds = [
        cast(dict[str, object], attempt.get("start")).get("kind")
        for _, attempt in attempts
        if isinstance(attempt.get("start"), dict)
    ]
    if origin is None:
        if "derived" in kinds:
            raise RunExportError(
                "an attempt starts as derived but the run has no origin"
            )
        return
    record = check_origin_shape(origin)
    start = record["start_checkpoint"]
    if attempts and (
        not isinstance(first, dict)
        or first.get("kind") != "derived"
        or kinds.count("derived") != 1
        or first.get("content_digest") != start["content_digest"]
        or first.get("name") != start["name"]
        or not _same(record["change_set"], attempts[0][1].get("change_set"))
    ):
        raise RunExportError(
            "exported run origin differs from the start of its first attempt"
        )

    try:
        source_ref = parse_cited_object(record["source_checkpoint_object"])
        source_bytes = read(source_ref)
        if Sha256Digest.from_bytes(source_bytes).value != record["source_checkpoint"]:
            raise RunExportError(
                "source checkpoint document digest differs from origin"
            )
        source = Checkpoint.from_document(
            require_canonical_json(source_bytes)
        ).document()
        for member, origin_member in (
            ("run_id", "source_run_id"),
            ("lock_digest", "source_lock_digest"),
            ("cut", "cut"),
        ):
            if not _same(source[member], record[origin_member]):
                raise RunExportError(f"source checkpoint {member} differs from origin")
        # The origin owns the source. Only the attempt owns the derived start.
        if not attempts:
            return
        assert isinstance(first, dict)
        derived = require_canonical_json(read(parse_cited_object(first["checkpoint"])))
        assert isinstance(derived, dict)
        if derived["kind"] != "derived_start":
            raise RunExportError("derived starting checkpoint kind differs")
        for member in ("cut", "components", "packages", "excluded"):
            if not _same(
                source.get(member, {} if member == "packages" else []),
                derived.get(member, {} if member == "packages" else []),
            ):
                raise RunExportError(
                    f"derived starting checkpoint {member} differs from source"
                )
        state = require_canonical_json(
            read(parse_cited_object(source["framework_state"]))
        )
        state = checkpoint_state(state)
        attempt = attempts[0][1]
        lock = require_canonical_json(read(parse_cited_object(attempt["lock"])))
        assert isinstance(lock, dict)
        expected = change_state(
            spec_from_document(attempt["spec"]),
            state,
            record["change_set"],
            lock["timebase"],
        )
        starting_state = require_canonical_json(
            read(parse_cited_object(derived["framework_state"]))
        )
        starting_state = checkpoint_state(starting_state)
        # Check exact state bytes by digest, independently of recording level.
        if Sha256Digest.from_bytes(
            canonical_bytes(expected)
        ) != Sha256Digest.from_bytes(canonical_bytes(starting_state)):
            raise RunExportError(
                "derived starting state differs from change(source state, change set)"
            )
        recording = derived["recording"]
        full = isinstance(recording, dict) and recording.get("messages") == "full"
        if state_digest(starting_state, full=full) != derived["state_digest"]:
            raise RunExportError("derived starting state digest differs")
    except RunExportError:
        raise
    except (KeyError, TypeError, ValueError, AssertionError) as error:
        raise RunExportError(f"derive check failed: {error}") from error
