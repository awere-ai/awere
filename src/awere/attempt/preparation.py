"""Starting runs and attempts: start, restore and derive (S10 10.2, 10.8; S7 7.3).

- `start_run` creates a run in an empty working store and its fresh attempt 1.
- `restore_run` starts a new attempt `RUN:attempt-N` of the same run from a
  checkpoint, with a restore change set: strict rebinds and non-causal settings.
  It is refused while an earlier attempt still runs, and after failed restore
  checks (S7 7.11.5), which it records.
- `derive_run` creates a new run in a new working store from a checkpoint, with a
  derive change set. Its origin names the source checkpoint, run, lock, cut and
  change set. Injections and `replace_pending` are checked against the
  checkpoint state (S4 4.11.3) and applied to it: the derived run's starting
  checkpoint `start` holds the changed state (S7 7.3.5, 7.11.6).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import cache
from pathlib import Path
from typing import Any, Protocol, cast

from awere.attempt.changes import (
    Change,
    ChangeError,
    Rebind,
    change_document,
    check_derive,
    check_restore,
    placed_changes,
)
from awere.attempt.checkpoints import (
    Published,
    checkpoint_closure,
    checkpoint_state,
    make_checkpoint,
    read_checkpoint,
    read_state,
    restore_checks,
    snapshot_checks,
)
from awere.attempt.controller import RunController, attempt_payload
from awere.attempt.hosts import Hosts
from awere.attempt.netrecovery import (
    Effects,
    NetworkChoice,
    cited_object_from_ref,
    committed_network,
    configure,
    effects_after,
    effects_refusal,
    key_refusals,
    list_ignore,
    records_after,
    route_sources,
)
from awere.attempt.policy import RunPolicy
from awere.attempt.recordings import (
    RecordingObjects,
    batches_of,
    load_recordings,
    recording_reader,
    recordings,
    restore_bindings,
    select_recordings,
    suffix_recording,
)
from awere.attempt.records import CHECKPOINT_PUBLISHED, COMMIT, RETRY
from awere.attempt.store import (
    LOCK_MEDIA,
    AuthoredInput,
    RunStore,
    StoreBusy,
    check_attempt_input,
    cited_object_doc,
    cited_object_from,
    preview_json,
    thaw,
)
from awere.attempt.tasklists import ambiguous, overlaps
from awere.attempt.values import AttemptEngineering, RunControlRefused
from awere.base.canonical import JsonValue, require_canonical_json
from awere.base.duration import DurationError, format_duration
from awere.base.refusal import Notice, Refusal, RefusalClass, Refused
from awere.lock.lock import Lock
from awere.lock.tags import probe_failure_tags
from awere.network.attempt import NetworkAttempt
from awere.schedule.model import ScheduleSpec
from awere.storage.retention import collect_garbage, owned_digests
from awere.values.common import CitedObjectReference
from awere.values.errors import ObjectIntegrityError, ObjectNotFoundError
from awere.values.storage import ObjectStore

ORIGIN_FORMAT = "awere.origin"
ORIGIN_FORMAT_VERSION = 1
"""The origin record of a derived contract 1.0 run (S7 7.3.5)."""
START = "start"
"""The store-local name of a derived run's starting checkpoint; the run's own
checkpoints are named `cp-ATTEMPT-N`, so it never collides with one."""


@dataclass(frozen=True, slots=True)
class Planned:
    """The attempt that a restore or derive starts, all from one lock.

    The lock is what the attempt records; the scheduling view, the policy and
    the host pool are made from that same lock, so the attempt runs exactly
    what it records.
    """

    lock: Lock
    spec: ScheduleSpec
    policy: RunPolicy
    pool: Hosts[Any]
    notices: tuple[Notice, ...] = ()
    check_value: ValueCheck | None = None
    """Checks the value of an injection or `replace_pending` against the schema of
    the port that receives it; None checks nothing."""
    network: NetworkAttempt | None = None
    """The attempt's mediator, for a lock with routes (S9 9.6.3)."""


class ValueRefused(Exception):
    """A change value does not conform to its port's schema: the JSON pointer of
    the offending part and why."""

    def __init__(self, pointer: str, reason: str) -> None:
        super().__init__(f"{pointer or '/'}: {reason}")
        self.pointer = pointer
        self.reason = reason


type ValueCheck = Callable[[str, str | None, str, object], object]
"""`check(instance, group, port, value)`: the value with its schema's defaults
applied, for the input port `port` of `instance` (a dynamic instance names its
`group`). Raises `ValueRefused`."""


type Planner = Callable[[Lock, Sequence[Change]], Planned]
"""Plans the attempt of a change set applied to a base lock (S6 6.6, S10 10.8).

Raises `Refused` when the changed lock does not plan."""


@dataclass(frozen=True, slots=True)
class Listed:
    """A published checkpoint and where it was published."""

    published: Published
    attempt_id: str
    sequence: int


def list_checkpoints(store: RunStore) -> list[Listed]:
    """Every checkpoint published in the store's journals, in order."""
    found: list[Listed] = []
    for attempt_id, _ in store.attempts():
        for sequence, record in store.iterate(attempt_id, only=(CHECKPOINT_PUBLISHED,)):
            published = read_checkpoint(
                store, cited_object_from(record.payload["checkpoint"])
            )
            found.append(Listed(published, attempt_id, sequence))
    return found


def find_checkpoint(store: RunStore, name: str) -> Listed:
    """A checkpoint by store-local name or content digest.

    Besides the checkpoints its journals publish, a derived run has the one it
    starts from, `start` (its attempt 1 starts from it, at sequence 0), so a
    restore or a derive can start there too. A name shared by two different
    checkpoints is ambiguous: refused (`checkpoint_ambiguous`); a digest never is.
    """
    found = [
        listed
        for listed in list_checkpoints(store)
        if name in (listed.published.checkpoint.name, listed.published.content_digest)
    ]
    starts = [
        Listed(
            read_checkpoint(store, cited_object_from(start["checkpoint"])),
            attempt_id,
            0,
        )
        for attempt_id, attempt in store.attempts()
        for start in [cast(Mapping[str, object], attempt["start"])]
        if start["kind"] == "derived"
        and name in (start["name"], start["content_digest"])
    ]
    digests = {listed.published.content_digest for listed in (*found, *starts)}
    if len(digests) > 1 and name not in digests:
        raise RunControlRefused(
            Refusal(
                "checkpoint_ambiguous",
                f"checkpoint {name}",
                "more than one checkpoint of the run has this name",
                "open it by its content digest (inspect shows each one's): "
                + ", ".join(sorted(digests)),
                RefusalClass.ENGINEERING,
            )
        )
    if found or starts:
        return (*found, *starts)[0]
    raise RunControlRefused(
        Refusal(
            "checkpoint_unknown",
            f"checkpoint {name}",
            "the store has no checkpoint with this name or digest",
            "name a published checkpoint (inspect lists them)",
            RefusalClass.ENGINEERING,
        )
    )


def _versions(lock: Lock) -> dict[str, dict[str, str]]:
    return {
        name: {
            "package_digest": i.component.package_digest,
            "manifest": i.component.manifest,
        }
        for name, i in sorted(lock.instances.items())
    }


def _raise_any(refusals: Sequence[Refusal]) -> None:
    """Raise `RunControlRefused` with `refusals`, if there are any."""
    if refusals:
        raise RunControlRefused(*refusals)


def _refuse_evaluators(policy: RunPolicy) -> None:
    """Evaluators are not hosts; they run on run exports (S2 2.2, S8)."""
    for name, instance in sorted({**policy.instances, **policy.groups}.items()):
        if instance.category == "evaluator":
            _raise_any(
                [
                    Refusal(
                        "evaluator_in_run",
                        f"evaluator {name} in a run",
                        "an evaluator is not a host and not part of the causal "
                        "schedule; it reads run exports and checkpoints (S2 2.2, S8)",
                        "remove it from the run and run it on the run's run export",
                        RefusalClass.ENGINEERING,
                    )
                ]
            )


type RouteSources = dict[str, dict[str, str | None]]


def prepare_fresh(
    lock: Lock,
    policy: RunPolicy,
    operation: str,
    network: NetworkAttempt | None,
    network_choice: NetworkChoice | None,
    network_checks: Sequence[tuple[str, Mapping[str, str]]],
    unchecked_credentials: set[str] | None = None,
) -> RouteSources:
    """Resolve routes and check that the attempt can use its source records."""
    _refuse_evaluators(policy)
    routes, refused = route_sources(lock, operation, network_choice)
    _raise_any(
        refused + key_refusals(network, routes, network_checks, unchecked_credentials)
    )
    if network is not None:
        configure(network, lock, routes)
    return routes


def fresh_payload(
    lock_ref: CitedObjectReference,
    lock: Lock,
    spec: ScheduleSpec,
    policy: RunPolicy,
    engineering: AttemptEngineering,
    routes: RouteSources,
    network: NetworkAttempt | None,
) -> dict[str, object]:
    return attempt_payload(
        lock=lock_ref,
        spec=spec,
        policy=policy,
        engineering=engineering,
        timebase=lock.timebase,
        start={"kind": "fresh"},
        sources={name: "live" for name in sorted(lock.instances)},
        component_versions=_versions(lock),
        route_sources=routes,
        substitution_checks=_checks(network),
    )


async def start_run(
    root: Path,
    run_id: str,
    lock: Lock,
    spec: ScheduleSpec,
    policy: RunPolicy,
    pool: Hosts[Any],
    *,
    engineering: AttemptEngineering = AttemptEngineering(),
    protect_data: bool = False,
    rerun_of: Mapping[str, object] | None = None,
    inherited_containment_tags: tuple[str, ...] = (),
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    network: NetworkAttempt | None = None,
    network_choice: NetworkChoice | None = None,
    network_checks: Sequence[tuple[str, Mapping[str, str]]] = (),
    authored_input: AuthoredInput | None = None,
    before_record: Callable[[], None] | None = None,
    routes: RouteSources | None = None,
    recording_objects: Mapping[str, RecordingObjects] | None = None,
) -> RunController:
    """Create the run and start its fresh attempt 1.

    Non-live route selections are already locked with their owned reply lists.
    `network_checks` holds the source's substitution key checks (S9 9.8).

    `rerun_of` is `{run_id, lock_digest}` of the lock a rerun planned again; the run
    record keeps it (S7 7.3.2). `before_record` publishes staged packages after
    the attempt's planning checks and before the store records their digests.
    """
    if routes is None:
        routes = prepare_fresh(
            lock,
            policy,
            "run" if rerun_of is None else "rerun",
            network,
            network_choice,
            network_checks,
        )
    lock_ref = preview_json(lock.to_document(), LOCK_MEDIA)
    payload = fresh_payload(lock_ref, lock, spec, policy, engineering, routes, network)
    if authored_input is not None:
        check_attempt_input(run_id, 1, payload, authored_input)
    store = RunStore(root)
    try:
        store.claim()
        for held in (recording_objects or {}).values():
            held.store(
                lambda data, media_type: store.storage.objects.put(
                    data, media_type=media_type
                )
            )
        store.put_json(lock.to_document(), LOCK_MEDIA)
        if before_record is not None:
            before_record()
        store.create_run(
            run_id,
            lock_ref,
            containment_tags=tuple(
                dict.fromkeys(
                    (*pool.containment_record().tags, *inherited_containment_tags)
                )
            ),
            protect_data=protect_data,
            rerun_of=rerun_of,
        )
        attempt_id = store.new_attempt(payload, authored_input=authored_input)
        run = RunController(
            store,
            attempt_id,
            spec,
            policy,
            pool,
            lock_digest=lock.digest,
            engineering=engineering,
            clock=clock,
            sleep=sleep,
            network=network,
        )
        await run.start()
    except BaseException:
        store.close()
        raise
    return run


def _checks(network: NetworkAttempt | None) -> dict[str, str] | None:
    """The attempt's `substitution_checks`, None without routes."""
    return None if network is None else dict(network.checks)


def _checks_of(record: Mapping[str, object]) -> Mapping[str, str]:
    """The `substitution_checks` of an attempt record, empty when it has none."""
    return cast(Mapping[str, str], record.get("substitution_checks", {}))


def latest_lock(store: RunStore) -> Lock:
    attempts = store.attempts()
    if attempts:
        reference = attempts[-1][1]["lock"]
    else:
        reference = store.run()[1]["lock"]
    return Lock.from_document(store.get_json(cited_object_from(reference)))


def _superseded(store: RunStore, listed: Listed) -> int:
    """Committed calls after the checkpoint's cut in its and later attempts."""
    count = 0
    later = False
    for attempt_id, _ in store.attempts():
        if attempt_id == listed.attempt_id:
            later = True
            count += store.count(attempt_id, COMMIT, listed.sequence + 1)
        elif later:
            count += store.count(attempt_id, COMMIT)
    return count


def _pending_retry_total(
    store: RunStore,
    attempts: Sequence[tuple[str, dict[str, object]]],
    run: Mapping[str, object],
    tags: list[str],
) -> int | None:
    """Finish a run summary interrupted after the last attempt update (S7B 7B.9.1)."""
    if not attempts or not attempts[-1][1].get("retried"):
        return None
    terminal = {"succeeded", "failed", "stopped"}
    previous = total = 0
    for _, attempt in attempts:
        previous = total
        if attempt["state"] in terminal:
            count = attempt.get("retried")
            if type(count) is not int or count < 0:
                return None
            total += count
    recorded = run.get("retried_executions")
    if type(recorded) is not int or recorded != previous or total == previous:
        return None
    expected = [f"includes {previous} retried executions"] if previous else []
    if [t for t in tags if t.startswith("includes ")] != expected:
        return None
    # Only the exceptional recovery path needs to rescan the journal.
    if store.count(attempts[-1][0], RETRY) != total - previous:
        return None
    return total


def claim_restore(store: RunStore, checkpoint: str, *, inspect: bool = False) -> None:
    try:
        if inspect:
            store.check_claim()
        else:
            store.claim()
    except StoreBusy:
        raise RunControlRefused(
            Refusal(
                "attempt_running",
                f"restore from {checkpoint}",
                "an earlier attempt of this run is still running; two continuations "
                "would compete (S7 7.3.4)",
                "stop the running attempt first",
                RefusalClass.ENGINEERING,
            )
        ) from None


async def restore_run(
    root: Path,
    checkpoint: str,
    planner: Planner,
    *,
    changes: Sequence[Change] = (),
    engineering: AttemptEngineering = AttemptEngineering(),
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    network_choice: NetworkChoice | None = None,
    authored_input: AuthoredInput | None = None,
    before_record: Callable[[], None] | None = None,
    protect_data: bool = False,
) -> RunController:
    """Start a new attempt of the run from a checkpoint (S10 10.8 restore).

    With routes, the effects after the checkpoint need `--acknowledge-effects`
    (`network_choice`, S10 10.6.1), and the routes take their source modes from it.

    The change set applies to the lock of the run's latest attempt; `planner`
    plans the changed lock, and the attempt records and runs what it planned.
    A refused plan is recorded as a refused restore, as the restore checks are
    (S7 7.11.5).

    Raises:
        RunControlRefused: another attempt runs, the change set is not a
            restore change set, the changed lock does not plan, or a restore
            check fails (recorded in the run).
    """
    store = RunStore(root)
    try:
        claim_restore(store, checkpoint)
        prepared = prepare_restore(
            store,
            checkpoint,
            planner,
            changes,
            network_choice,
            on_refused=lambda published, refusals: record_refused_restore(
                store, published, refusals
            ),
        )
    except BaseException:
        store.close()
        raise
    return await begin_restore(
        store,
        prepared,
        changes,
        engineering,
        clock=clock,
        sleep=sleep,
        authored_input=authored_input,
        before_record=before_record,
        protect_data=protect_data,
    )


def record_refused_restore(
    store: RunStore,
    published: Published,
    refusals: Sequence[Refusal],
) -> None:
    _, run = store.run()
    refused = list(cast(list[object], run.get("refused_restores", [])))
    refused.append(
        {
            "checkpoint": published.content_digest,
            "refusals": [r.to_document() for r in refusals],
        }
    )
    store.update_run({"refused_restores": refused})


@dataclass(frozen=True, slots=True)
class PreparedRestore:
    listed: Listed
    base_lock: Lock
    planned: Planned
    routes: RouteSources
    effects: Effects
    superseded: int
    recording_objects: Mapping[str, RecordingObjects]


def prepare_restore(
    store: RunStore,
    checkpoint: str,
    planner: Planner,
    changes: Sequence[Change],
    network_choice: NetworkChoice | None,
    *,
    unchecked_credentials: Callable[[], set[str] | None] = lambda: None,
    on_refused: Callable[[Published, Sequence[Refusal]], None] | None = None,
) -> PreparedRestore:
    """Check the checkpoint, changes and network continuation against one store view."""
    listed = find_checkpoint(store, checkpoint)
    published = listed.published
    lock = latest_lock(store)
    refusals = check_restore(changes, lock)
    refusals += snapshot_checks(published, what="restore")
    refusals += ambiguous(published.checkpoint, store.get_json, "restore")
    planned: Planned | None = None
    after = records_after(store, listed.attempt_id, listed.sequence)
    body = recording_reader(store.storage.objects)
    if not refusals:
        try:
            run, _ = store.run()
            cut_lock = Lock.from_document(
                store.get_json(
                    cited_object_from(store.attempt(listed.attempt_id)["lock"])
                )
            )

            @cache
            def history():
                return (
                    committed_network(
                        store,
                        after=(listed.attempt_id, listed.sequence),
                        include_package_sources=frozenset(
                            cast(Mapping[str, object], lock.network.get("packages", {}))
                        ),
                    ),
                    batches_of(store),
                )

            def read(route: str, mode: str) -> RecordingObjects:
                committed, batches = history()
                return suffix_recording(
                    lock, route, run, committed, batches, body, cached=mode == "cached"
                )

            selected, new_lists = select_recordings(
                restore_bindings(lock, cut_lock),
                "restore",
                network_choice,
                run,
                store.created(),
                read,
            )
            planned = planner(selected, changes)
        except Refused as refused:
            refusals += refused.refusals
    if planned is not None:
        refusals += restore_checks(
            store,
            published,
            components={
                name: (i.component.package_digest, i.component.manifest)
                for name, i in planned.lock.instances.items()
            },
            code_matches=planned.pool.code_matches,
        )
        routes, refused = route_sources(planned.lock, "restore", network_choice)
        refusals += refused
        effects = replace(
            effects_after(after, planned.lock).with_packages(
                published.checkpoint.packages, published.checkpoint.attempt_id
            ),
            overlapped=overlaps(
                published.checkpoint,
                store.get_json,
                lambda ref: store.storage.objects.get(cited_object_from_ref(ref)),
                list_ignore(planned.lock),
            ),
        )
        refusals += effects_refusal(
            effects, network_choice, f"restore from {checkpoint}"
        )
        refusals += key_refusals(
            planned.network,
            routes,
            [
                (f"attempt {attempt_id}", _checks_of(attempt))
                for attempt_id, attempt in store.attempts()
            ],
            unchecked_credentials(),
        )
    if refusals and on_refused is not None:
        on_refused(published, refusals)
    _raise_any(refusals)
    assert planned is not None
    if planned.network is not None:
        held = load_recordings(planned.lock, body, skip=new_lists) | new_lists
        planned.network.recordings = recordings(planned.lock, held)
        configure(
            planned.network,
            planned.lock,
            routes,
            recording_state=read_state(store, published.checkpoint).get(
                "recording_positions", {}
            ),
        )
    return PreparedRestore(
        listed, lock, planned, routes, effects, _superseded(store, listed), new_lists
    )


def restore_payload(
    lock_ref: CitedObjectReference,
    prepared: PreparedRestore,
    changes: Sequence[Change],
    engineering: AttemptEngineering,
) -> dict[str, object]:
    published = prepared.listed.published
    planned, routes, effects = prepared.planned, prepared.routes, prepared.effects
    new_lock = planned.lock
    payload = attempt_payload(
        lock=lock_ref,
        spec=planned.spec,
        policy=planned.policy,
        engineering=engineering,
        timebase=new_lock.timebase,
        start={
            "kind": "restored",
            "checkpoint": cited_object_doc(published.object),
            "name": published.checkpoint.name,
            "content_digest": published.content_digest,
        },
        sources={name: "live" for name in sorted(new_lock.instances)},
        changes=change_document(changes),
        component_versions=_versions(new_lock),
        route_sources=routes,
        effects=effects.document(True) if routes else None,
        substitution_checks=_checks(planned.network),
    )
    payload["superseded"] = prepared.superseded
    return payload


async def begin_restore(
    store: RunStore,
    prepared: PreparedRestore,
    changes: Sequence[Change],
    engineering: AttemptEngineering,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    authored_input: AuthoredInput | None = None,
    before_record: Callable[[], None] | None = None,
    protect_data: bool = False,
) -> RunController:
    published = prepared.listed.published
    planned = prepared.planned
    new_lock = planned.lock
    lock_ref = preview_json(new_lock.to_document(), LOCK_MEDIA)
    payload = restore_payload(lock_ref, prepared, changes, engineering)
    try:
        if authored_input is not None:
            check_attempt_input(
                store.run()[0], len(store.attempts()) + 1, payload, authored_input
            )
        for held in prepared.recording_objects.values():
            held.store(
                lambda data, media_type: store.storage.objects.put(
                    data, media_type=media_type
                )
            )
        store.put_json(new_lock.to_document(), LOCK_MEDIA)

        def publish() -> None:
            if before_record is not None:
                before_record()
            attempts = store.attempts()
            for attempt_id, attempt in attempts:
                if attempt.get("state") in ("starting", "running", "paused", "held"):
                    store.update_attempt(attempt_id, {"state": "interrupted"})
            _, run = store.run()
            updates: dict[str, object] = {}
            if protect_data and not run["protect_data"]:
                updates["protect_data"] = True
            tags = list(cast(list[str], run.get("tags", [])))
            pending = _pending_retry_total(store, attempts, run, tags)
            if pending is not None:
                tags = [t for t in tags if not t.startswith("includes ")]
                tags.append(f"includes {pending} retried executions")
                updates.update(retried_executions=pending, tags=tags)
            added = list(planned.pool.containment_record().tags)
            if any(isinstance(change, Rebind) for change in changes):
                added.append("patched")
            if set(added) - set(tags):
                updates["tags"] = list(dict.fromkeys([*tags, *added]))
            if updates:
                store.update_run(updates)

        attempt_id = store.new_attempt(
            payload, authored_input=authored_input, before_record=publish
        )
    except BaseException:
        store.close()
        raise
    run_controller = RunController(
        store,
        attempt_id,
        planned.spec,
        planned.policy,
        planned.pool,
        lock_digest=new_lock.digest,
        engineering=engineering,
        start=published,
        start_kind="restored",
        dynamic_instances=cast(
            Mapping[str, Mapping[str, object]],
            published.checkpoint.journal.get("members", {}),
        ),
        clock=clock,
        sleep=sleep,
        network=planned.network,
    )
    try:
        await run_controller.start()
    except BaseException:
        store.close()
        raise
    return run_controller


class _JsonSource(Protocol):
    def get_json(self, cited_object: CitedObjectReference, /) -> JsonValue: ...


def journaled_engineering(
    store: _JsonSource, attempt: Mapping[str, object]
) -> AttemptEngineering:
    """The settings that an attempt record journaled (defaults if it has none),
    with times in ticks of that attempt's lock."""
    document = attempt.get("engineering")
    if not isinstance(document, dict):
        return AttemptEngineering()
    lock = Lock.from_document(store.get_json(cited_object_from(attempt["lock"])))
    return AttemptEngineering.from_document(document, lock.timebase)


def _placed_changes(
    spec: ScheduleSpec,
    state: Mapping[str, object],
    changes: Sequence[Change],
    timebase: int,
    check: ValueCheck | None = None,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """The changed state and the change set as the run records it (every `inject`
    with the time it was placed at); the pure change function's refusals are
    presented to the caller."""
    components = cast(Mapping[str, Mapping[str, object]], state.get("components", {}))

    def group(name: str) -> str | None:
        return cast(str | None, components.get(name, {}).get("group"))

    def checked(what: str, instance: str, port: str, value: object) -> object:
        try:
            assert check is not None
            return check(instance, group(instance), port, value)
        except ValueRefused as refused:
            raise Refused(
                Refusal(
                    "change_value_invalid",
                    what,
                    f"the value for {instance}.{port} does not conform to the "
                    f"port's schema at {refused.pointer or 'its root'}: "
                    f"{refused.reason}",
                    "give a value that conforms to the schema of the receiving port",
                    RefusalClass.VALIDITY,
                    refused.pointer,
                )
            ) from None

    try:
        return placed_changes(
            spec,
            state,
            change_document(changes),
            timebase,
            checked if check is not None else None,
        )
    except DurationError as error:
        _raise_any(
            [
                Refusal(
                    "change_invalid",
                    "change time",
                    str(error),
                    "give a time in seconds within the run's tick range",
                    RefusalClass.VALIDITY,
                )
            ]
        )
    except ChangeError as error:
        if error.code == "instance_unknown":
            _raise_any([_unknown(error.what)])
        if error.code == "change_before_tau":
            _raise_any([_refused_change(error.what, error.earliest, timebase)])
        if error.code == "change_after_end":
            _raise_any(
                [
                    Refusal(
                        error.code,
                        error.what,
                        f"the logical end of the run is {_seconds(cast(int, spec.end_time), timebase)} s, so the change would never take effect",
                        "give the change a time before the logical end",
                        RefusalClass.VALIDITY,
                    )
                ]
            )
        if error.code == "input_unknown":
            _raise_any(
                [
                    Refusal(
                        "input_unknown",
                        error.what,
                        "the checkpoint has no pending or held input with this id",
                        "name an input of the checkpoint state (inspect lists them)",
                        RefusalClass.VALIDITY,
                    )
                ]
            )
        _raise_any(
            [
                Refusal(
                    "instance_not_live",
                    error.what,
                    "the target ended or was removed at the checkpoint, so nothing would receive the injection",
                    "inject into a component that is live at the checkpoint, or derive from an earlier checkpoint",
                    RefusalClass.VALIDITY,
                )
            ]
        )
    raise AssertionError("unreachable")


def _seconds(ticks: int, timebase: int) -> str:
    """A tick time as the seconds a user writes in a change set."""
    return format_duration(Fraction(ticks, timebase))


def _unknown(name: str) -> Refusal:
    return Refusal(
        "instance_unknown",
        f"change of {name}",
        "the checkpoint has no such component",
        "name a component of the checkpoint",
        RefusalClass.VALIDITY,
    )


def _refused_change(what: str, earliest: int | None, timebase: int) -> Refusal:
    fix = (
        f"apply it at or after {_seconds(earliest, timebase)} s (the earliest "
        "acceptable time)"
        if earliest is not None
        else "take a checkpoint at a later time and derive from it"
    )
    return Refusal(
        "change_before_tau",
        what,
        "a component has already advanced past the time from which the change "
        "would reach it, so the change would act on its past (S4 4.11.3)",
        fix,
        RefusalClass.VALIDITY,
    )


@dataclass(frozen=True, slots=True)
class DeriveSource:
    """Where a derive starts: a checkpoint, its objects, lock and source run.

    A working store gives one (`store_source`), and so does a checkpoint file,
    which carries the checkpoint's closure and lock but no journal (S7 7.4.5),
    and a run of a run export. `lock` is the lock the checkpoint was taken under.
    """

    objects: ObjectStore
    published: Published
    lock: Lock
    run_id: str
    export_digest: str | None = None
    protect_data: bool = False
    """The source run's recorded protection, inherited by the derived run (S7 7.4.4)."""
    network: tuple[tuple[str, Mapping[str, object]], ...] = ()
    """The committed network records after the cut in the effective history,
    as `(attempt, payload)`; none for a standalone checkpoint file."""
    effects: tuple[tuple[str, Mapping[str, object]], ...] = ()
    """The `run.network` records after the checkpoint in its attempt and in every
    later one: the effects that need an acknowledgement (S9 9.10.7 item 4); none for
    a file."""
    substitution_checks: Mapping[str, str] = field(default_factory=dict)
    """The check values of the substitution keys the checkpoint's attempt held, or
    that its checkpoint file carries (S9 9.8)."""

    containment_tags: tuple[str, ...] = ()
    """Accepted probe-failure tags inherited from the source run (S9 9.16.3)."""
    created: int | None = None
    batches: Callable[[], Mapping[tuple[str, str], tuple[int, int]]] | None = None


def store_source(store: RunStore, checkpoint: str) -> DeriveSource:
    """The derive source of a checkpoint in a working store: its objects, and
    the lock of the attempt that took it."""
    listed = find_checkpoint(store, checkpoint)
    run_id, run = store.run()
    attempt = store.attempt(listed.attempt_id)
    lock = Lock.from_document(store.get_json(cited_object_from(attempt["lock"])))
    return DeriveSource(
        store.storage.objects,
        listed.published,
        lock,
        run_id,
        protect_data=cast(bool, run["protect_data"]),
        created=store.created(),
        batches=lambda: batches_of(store),
        network=committed_network(
            store,
            after=(listed.attempt_id, listed.sequence),
            include_package_sources=frozenset(
                cast(Mapping[str, object], lock.network.get("packages", {}))
            ),
        ),
        effects=records_after(store, listed.attempt_id, listed.sequence),
        substitution_checks=_checks_of(attempt),
        containment_tags=probe_failure_tags(cast(list[str], run.get("tags", []))),
    )


async def derive_run(
    source_root: Path,
    checkpoint: str,
    target_root: Path,
    run_id: str,
    planner: Planner,
    *,
    changes: Sequence[Change] = (),
    engineering: AttemptEngineering = AttemptEngineering(),
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> RunController:
    """Create a new run from a checkpoint of a working store (S10 10.8 derive).

    The change set applies to the lock the checkpoint was taken under;
    `planner` plans the changed lock, which the derived run records and runs.

    Raises:
        RunControlRefused: a change is refused, or the run id is the source's.
        Refused: the changed lock does not plan.
    """
    source = RunStore(source_root, read_only=True)
    try:
        prepared = await derive_from(
            store_source(source, checkpoint),
            target_root,
            run_id,
            planner,
            changes=changes,
            engineering=engineering,
            clock=clock,
            sleep=sleep,
        )
    finally:
        source.close()
    return prepared


async def derive_from(
    source: DeriveSource,
    target_root: Path,
    run_id: str,
    planner: Planner,
    *,
    changes: Sequence[Change] = (),
    engineering: AttemptEngineering = AttemptEngineering(),
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    network_choice: NetworkChoice | None = None,
    authored_input: AuthoredInput | None = None,
    before_record: Callable[[], None] | None = None,
    protect_data: bool = False,
) -> RunController:
    """Create a new run from any derive source: a working store, a checkpoint
    file or a run of a run export.

    Raises:
        RunControlRefused: a change is refused, or the run id is the source's.
        Refused: the changed lock does not plan.
    """
    prepared = prepare_derive(source, run_id, planner, changes, network_choice)
    return await begin_derive(
        source,
        prepared,
        target_root,
        run_id,
        changes,
        engineering,
        clock=clock,
        sleep=sleep,
        authored_input=authored_input,
        before_record=before_record,
        protect_data=protect_data,
    )


@dataclass(frozen=True, slots=True)
class PreparedDerive:
    planned: Planned
    routes: RouteSources
    effects: Effects
    state: dict[str, object]
    recorded: list[dict[str, object]]
    closure: tuple[CitedObjectReference, ...]
    recording_objects: Mapping[str, RecordingObjects]


def prepare_derive(
    source: DeriveSource,
    run_id: str | None,
    planner: Planner,
    changes: Sequence[Change],
    network_choice: NetworkChoice | None,
    *,
    unchecked_credentials: Callable[[], set[str] | None] = lambda: None,
) -> PreparedDerive:
    """Check a derive and place its changes in the in-memory checkpoint state."""
    published = source.published
    source_run_id = source.run_id
    if run_id == source_run_id:
        _raise_any(
            [
                Refusal(
                    "run_id_reused",
                    f"derive into run {run_id}",
                    "a derived run is a new trajectory; a run id names one run only",
                    "choose a new run id",
                    RefusalClass.VALIDITY,
                )
            ]
        )
    lock = source.lock
    if lock.digest != published.checkpoint.lock_digest:
        _raise_any(
            [
                Refusal(
                    "lock_mismatch",
                    f"derive from checkpoint {published.checkpoint.name}",
                    "the lock given with the checkpoint is not the lock it was taken under",
                    "derive from the checkpoint's own store or checkpoint file",
                    RefusalClass.VALIDITY,
                )
            ]
        )
    _raise_any(check_derive(changes, lock))
    _raise_any(snapshot_checks(published, what="derive"))

    def read(ref: CitedObjectReference) -> object:
        return thaw(require_canonical_json(source.objects.get_document(ref)))

    original = published.checkpoint
    try:
        # Verified (streamed) before anything is written: a damaged source is the
        # source's fault, not an internal error.
        closure = checkpoint_closure(source.objects, published)
    except (ObjectIntegrityError, ObjectNotFoundError) as error:
        raise RunControlRefused(
            Refusal(
                "checkpoint_integrity_invalid",
                f"derive from checkpoint {original.name}",
                "an object of the checkpoint's closure is missing or does not "
                f"match its digest: {error}",
                "derive from another checkpoint, or from an intact copy of this one",
                RefusalClass.VALIDITY,
            )
        ) from None
    _raise_any(ambiguous(published.checkpoint, read, "derive"))
    body = recording_reader(source.objects)

    @cache
    def batches():
        return None if source.batches is None else source.batches()

    selected, new_lists = select_recordings(
        lock,
        "derive",
        network_choice,
        source.run_id,
        source.created,
        lambda route, mode: suffix_recording(
            lock,
            route,
            source.run_id,
            source.network,
            batches(),
            body,
            cached=mode == "cached",
        ),
    )
    planned = planner(selected, changes)
    routes, refused = route_sources(planned.lock, "derive", network_choice)
    effects = replace(
        effects_after(source.effects, planned.lock).with_packages(
            published.checkpoint.packages, published.checkpoint.attempt_id
        ),
        overlapped=overlaps(
            published.checkpoint,
            read,
            lambda ref: source.objects.get(cited_object_from_ref(ref)),
            list_ignore(planned.lock),
        ),
    )
    _raise_any(
        refused
        + effects_refusal(
            effects, network_choice, f"derive from {published.checkpoint.name}"
        )
        + key_refusals(
            planned.network,
            routes,
            [("the source checkpoint", source.substitution_checks)],
            unchecked_credentials(),
        )
    )
    new_lock = planned.lock
    new_policy = planned.policy
    _refuse_evaluators(new_policy)
    state = checkpoint_state(read(published.checkpoint.framework_state))
    held = load_recordings(new_lock, body, skip=new_lists) | new_lists
    if planned.network is not None:
        planned.network.recordings = recordings(new_lock, held)
        configure(
            planned.network,
            planned.lock,
            routes,
            recording_state=state.get("recording_positions", {}),
        )
    # Injections and `replace_pending` belong to the start's framework state,
    # so a restore from `start` keeps them (S7 7.3.5).
    state, recorded = _placed_changes(
        planned.spec, state, changes, new_lock.timebase, planned.check_value
    )
    return PreparedDerive(
        planned, routes, effects, state, recorded, tuple(closure), held
    )


def derived_start(
    source: DeriveSource,
    prepared: PreparedDerive,
    run_id: str,
    put_json: Callable[[object, str], CitedObjectReference],
) -> Published:
    original = source.published.checkpoint
    planned = prepared.planned
    return make_checkpoint(
        put_json,
        run_id=run_id,
        attempt_id=f"{run_id}:attempt-1",
        name=START,
        kind="derived_start",
        lock_digest=planned.lock.digest,
        cut=original.cut,
        state=prepared.state,
        full=planned.policy.full,
        components=original.components,
        recording=planned.policy.recording_document(),
        excluded=original.excluded,
        journal={"members": original.journal.get("members", {})},
        packages=original.packages,
    )


def derive_payload(
    lock_ref: CitedObjectReference,
    prepared: PreparedDerive,
    engineering: AttemptEngineering,
    start: Published,
) -> dict[str, object]:
    planned, routes, effects = prepared.planned, prepared.routes, prepared.effects
    new_lock, new_policy = planned.lock, planned.policy
    return attempt_payload(
        lock=lock_ref,
        spec=planned.spec,
        policy=new_policy,
        engineering=engineering,
        timebase=new_lock.timebase,
        start={
            "kind": "derived",
            "checkpoint": cited_object_doc(start.object),
            "name": start.checkpoint.name,
            "content_digest": start.content_digest,
        },
        sources={name: "live" for name in sorted(new_lock.instances)},
        changes=prepared.recorded,
        component_versions=_versions(new_lock),
        route_sources=routes,
        effects=effects.document(True) if routes else None,
        substitution_checks=_checks(planned.network),
    )


async def begin_derive(
    source: DeriveSource,
    prepared: PreparedDerive,
    target_root: Path,
    run_id: str,
    changes: Sequence[Change],
    engineering: AttemptEngineering,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    authored_input: AuthoredInput | None = None,
    before_record: Callable[[], None] | None = None,
    protect_data: bool = False,
) -> RunController:
    published = source.published
    original = published.checkpoint
    source_run_id = source.run_id
    planned = prepared.planned
    new_lock, new_policy = planned.lock, planned.policy
    recorded = prepared.recorded
    objects = source.objects
    target = RunStore(target_root)
    try:
        target.claim()
        for ref in prepared.closure:
            target.storage.objects.copy_from(objects, ref)
        # The derived run starts from a checkpoint of its own, under its own
        # lock, named `start`: the source's state with the placed changes
        # applied, and its snapshots. The origin names the
        # source checkpoint by content digest.
        start = derived_start(source, prepared, run_id, target.put_json)
        origin = {
            "format": ORIGIN_FORMAT,
            "version": ORIGIN_FORMAT_VERSION,
            "source_checkpoint": published.content_digest,
            "source_checkpoint_object": cited_object_doc(published.object),
            "source_run_id": source_run_id,
            "source_lock_digest": original.lock_digest,
            "cut": dict(original.cut),
            "change_set": recorded,
            "source_export_root": source.export_digest,
            "start_checkpoint": {
                "content_digest": start.content_digest,
                "name": start.checkpoint.name,
            },
        }
        tags = ["derived"]
        if any(isinstance(c, Rebind) for c in changes):
            tags.append("patched")
        for held in prepared.recording_objects.values():
            held.store(
                lambda data, media_type: target.storage.objects.put(
                    data, media_type=media_type
                )
            )
        lock_ref = target.put_json(new_lock.to_document(), LOCK_MEDIA)
        payload = derive_payload(lock_ref, prepared, engineering, start)
        if authored_input is not None:
            check_attempt_input(run_id, 1, payload, authored_input)
        if before_record is not None:
            before_record()
        target.create_run(
            run_id,
            lock_ref,
            origin=origin,
            tags=tags,
            containment_tags=tuple(
                dict.fromkeys(
                    (*planned.pool.containment_record().tags, *source.containment_tags)
                )
            ),
            protect_data=protect_data or source.protect_data,
        )
        attempt_id = target.new_attempt(payload, authored_input=authored_input)
        # The origin owns the source document and its closure, including the
        # source state even when placement wrote a different starting state.
        storage = target.storage
        collect_garbage(storage, owned_digests(storage), delete=True)
    except BaseException:
        target.close()
        raise
    controller = RunController(
        target,
        attempt_id,
        planned.spec,
        new_policy,
        planned.pool,
        lock_digest=new_lock.digest,
        engineering=engineering,
        start=start,
        start_kind="derived",
        dynamic_instances=cast(
            Mapping[str, Mapping[str, object]],
            start.checkpoint.journal.get("members", {}),
        ),
        clock=clock,
        sleep=sleep,
        network=planned.network,
    )
    try:
        await controller.start()
    except BaseException:
        target.close()
        raise
    return controller
