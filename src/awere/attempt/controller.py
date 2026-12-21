"""The contract 1.0 run controller: one attempt, driven and persisted (S10, S7).

`RunController` drives the scheduler through a `Fold` and a `Hosts`. Every
scheduler operation is journaled with its consequences before its outputs reach
a host (S7 7.8.3), under the lock's durability mode. On a failure it writes the
failure record first, then follows the preset (S10 10.4): a single-step retry
after catching up the failed instance on a fresh host (S10 10.6), a hold with a
named fix, or the end of the attempt. Holds and pauses stop dispatching; calls in
flight complete. Commands: `pause`, `resume`, `checkpoint`, `stop` (`now`), and
the read-only `inspect`. There is no live injection; changes go through derive.

The controller keeps the dispatch loop, the launches, failures, retries, holds,
commands, checkpoints and the end. Three lifecycles are delegated, each given the
operations it uses and owning its own state: the execution of a catch-up script
(`attempt.catchup_run`), the captures and their replay and restore lists
(`attempt.captures`) and the bodies of network records (`attempt.bodies`). A host
belongs to the operation that launched it: the start, a dynamic instance's
initialization or a catch-up; the controller ends it after a failure, at a removal
and at the end.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from itertools import chain
from typing import Any, cast

from awere.attempt.bodies import NetworkBodies
from awere.attempt.captures import (
    Captures,
    MediatorGone,
    cut_document,
    mediator_lost,
    serving,
)
from awere.attempt.catchup import NoCatchUp
from awere.attempt.catchup_run import (
    UNAVAILABLE_FIX,
    CatchUpFailed,
    CatchUpRefused,
    CatchUpRunner,
    Diverged,
    diverged_reason,
    snapshot_refused_reason,
)
from awere.attempt.checkpoints import (
    ComponentCapture,
    Published,
    commits_before_start,
    make_checkpoint,
    published_record,
    read_state,
)
from awere.attempt.fold import Fold
from awere.attempt.hosts import (
    Evidence,
    HostFailure,
    Hosts,
    Launch,
    MeasuredClock,
    RestoreRefused,
)
from awere.attempt.policy import InstancePolicy, RunPolicy
from awere.attempt.records import (
    ATTEMPT_ENDED,
    ATTEMPT_STARTED,
    COMMIT,
    EVIDENCE,
    FAILURE,
    HOLD,
    HOLD_EXPIRED,
    HOST_STARTED,
    INITIALIZED,
    NETWORK,
    OUTPUT_DIRECTORIES,
    PAUSED,
    RECORDING_SELECTED,
    RESUMED,
    RETRY,
    Record,
    base_execution,
    encode_timers,
    pos,
    retry_execution,
)
from awere.attempt.recovery import (
    Action,
    Decision,
    Observed,
    Phase,
    decide,
    no_catch_up_reasons,
)
from awere.attempt.specdoc import spec_document
from awere.attempt.store import (
    EVIDENCE_MEDIA,
    LOG_MEDIA,
    RunStore,
    cited_object_doc,
    cited_object_from,
)
from awere.attempt.values import (
    AttemptEngineering,
    AttemptState,
    Hold,
    OpenCall,
    RunControlRefused,
    Slot,
    Status,
    hold_document,
)
from awere.attempt.views import Views, attempt_directory, parse_views
from awere.base.refusal import Refusal, RefusalClass
from awere.base.viewfiles import VIEWS_DIRECTORY
from awere.framework_digest import framework_digest
from awere.logical_time.position import Position, after
from awere.network.attempt import (
    Fenced,
    NetworkAttempt,
    Serving,
)
from awere.network.mediator import MediatorLost
from awere.network.replay import (
    Occurrences,
)
from awere.schedule.engine import Bound, InstanceAdded
from awere.schedule.model import CallRequest, Result, ScheduleSpec, TimerSet
from awere.schedule.policy import Threshold
from awere.schedule.records import EndRecord
from awere.schedule.safetime import GraphView, frontier
from awere.schedule.state import Status as ComponentStatus
from awere.values.common import CitedObjectReference
from awere.version import __version__

CODE_CHANGED_TAG = "code changed during a run"
"""The run tag of a run whose unpacked code changed while an attempt ran it."""
BUNDLE_MODIFIED = "bundle_modified"
"""The code of the run record's notice that names the changed paths of a bundle."""


def _waits(timeout: float) -> str:
    """What an unattended hold says about its deadline."""
    if timeout <= 0:
        return "the attempt ends as failed at once (hold_expired)"
    return (
        f"unless it is resumed within {timeout:g} s the attempt ends as failed "
        "(hold_expired)"
    )


def _repeats(failure: HostFailure, fenced: Fenced) -> None:
    """What the fence of a failed execution found that a repeat would ask again
    (S10 10.5 item 3, S9 9.10.7 item 2)."""
    failure.uncertain = failure.uncertain or fenced.uncertain > 0
    if fenced.unanswered:
        failure.repeats = "a request was sent and its outcome is unresolved"
    elif fenced.late:
        failure.repeats = (
            "a request was sent and its answer arrived after the call had failed"
        )
    elif fenced.digested:
        failure.repeats = (
            "a request was sent and the record keeps its answer as a digest only"
        )


def _debug_containment(spec: ScheduleSpec) -> dict[str, object]:
    """The effective profile of `run.attempt_started`: nothing builds a sandbox yet."""
    names = [decl.name for decl in spec.instances]
    names += [group.id for group in spec.dynamic_instances]
    return {
        "instances": {name: {"level": "debug"} for name in sorted(names)},
        "backends": {},
        "probes": {},
        "resources": "none",
        "network": None,
    }


@dataclass
class _Outcome:
    """What a call task reports back to the loop."""

    name: str
    request: CallRequest
    execution: str
    result: Result | None = None
    duration: int | None = None
    round_trip: int | None = None
    charge: int = 0
    task_steps: tuple[str, ...] | None = None
    failure: HostFailure | None = None
    phase: Phase = Phase.CALL
    diverged: Diverged | None = None
    refusal: Refusal | None = None
    tag: str | None = None


class _AttemptJournal:
    """The attempt's journal, from which the fold rereads its records (S7)."""

    def __init__(self, store: RunStore, attempt_id: str) -> None:
        self.store = store
        self.attempt_id = attempt_id

    def position(self) -> int:
        return self.store.last_sequence(self.attempt_id)

    def since(self, position: int) -> Iterator[Record]:
        for _, record in self.store.iterate(self.attempt_id, position + 1):
            yield record


class RunController:
    """Drive and persist one attempt of a 1.0 run.

    Args:
        store: the run's working store, claimed by this attempt.
        attempt_id: the attempt record created for it.
        spec: the scheduling spec of the attempt.
        policy: the run-control policy of the attempt's lock.
        pool: the hosts.
        lock_digest: the digest of the attempt's lock.
        start: the checkpoint the attempt is restored from, or None (fresh).
        dynamic_instances: launch facts of the dynamic instances live in `start`.
        clock: monotonic seconds, for hold timeouts.
        sleep: waits for retry backoff.
    """

    def __init__(
        self,
        store: RunStore,
        attempt_id: str,
        spec: ScheduleSpec,
        policy: RunPolicy,
        pool: Hosts[Any],
        *,
        lock_digest: str,
        engineering: AttemptEngineering = AttemptEngineering(),
        start: Published | None = None,
        start_kind: str = "fresh",
        dynamic_instances: Mapping[str, Mapping[str, object]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        network: NetworkAttempt | None = None,
    ) -> None:
        # The attempt and what it is given.
        self.store = store
        self.attempt_id = attempt_id
        self.run_id = attempt_id.rpartition(":attempt-")[0]
        self.spec = spec
        self.policy = policy
        self.pool = pool
        self.lock_digest = lock_digest
        self.engineering = engineering
        self.start_checkpoint = start
        self.start_kind = start_kind
        self.clock = clock
        self.sleep = sleep
        self.network = network
        """The attempt's mediator, for a run with routes (S9 9.6.3)."""
        self.packages = pool.packages
        """The attempt's network packages (S9 9.6.9), from the pool; None without
        packages."""
        self.views: Views | None = None
        """The attempt's view store (S8), made when the attempt starts."""

        # Its state, its fold and its hosts.
        self.state = AttemptState.STARTING
        self.fold: Fold | None = None
        self.slots: dict[str, Slot] = {}
        self.dynamic_instances: dict[str, dict[str, object]] = {
            name: dict(value) for name, value in (dynamic_instances or {}).items()
        }
        self.unstarted: set[str] = set()
        self._initial: dict[str, Sequence[TimerSet]] = {}
        self.lost: set[str] = set()
        """Instances without a host that no failed call will bring back (terminated
        after a failed capture); `resume` relaunches and catches them up."""
        self._uncertain_failures: set[str] = set()
        self.closing: set[asyncio.Task[None]] = set()
        """Hosts being closed because their component ended or was removed."""
        self._output_notices: list[dict[str, object]] = []

        # Calls and initializations in flight.
        self.tasks: dict[asyncio.Task[_Outcome], str] = {}
        self._cancelled: list[asyncio.Task[_Outcome]] = []
        """Call tasks that a stop or the end cancelled, which it awaits."""
        self.init_tasks: dict[
            asyncio.Task[Sequence[TimerSet] | HostFailure], InstanceAdded
        ] = {}
        self.to_initialize: list[InstanceAdded] = []
        self._pending_init: dict[str, tuple[InstanceAdded, Decision]] = {}
        self.call_sequence: dict[str, int] = {}

        # Failures, retries and holds.
        self.open: dict[str, OpenCall] = {}
        self.retries: dict[str, int] = {}
        self.retried = 0
        self.failures = 0
        self._logs: dict[str, tuple[CitedObjectReference, tuple[str, ...]]] = {}
        """The stored host log of each failure record, by failure id."""
        self.not_deterministic: set[str] = set()
        self.hold: Hold | None = None
        self._expired = False
        self._resuming = False
        """A console `resume` is relaunching components: the hold neither expires
        nor is abandoned meanwhile, so that a resume that has begun is finished."""
        self._abandon = False
        self._end_failed: tuple[str, str] | None = None

        # Checkpoints.
        self.published = 0
        """Checkpoints this attempt published (their records are in the journal)."""
        self.last_checkpoint: Published | None = None
        self._checkpoint_requests: list[asyncio.Future[Published]] = []
        self._scheduled_retry: Mapping[str, object] | None = None
        """The cut of a scheduled checkpoint whose capture failed, retried after
        the resume (S10 10.3)."""

        # The loop and its end.
        self._stop: str | None = None
        self._wake = asyncio.Event()
        self.pool.on_measured_write = self._wake.set
        self._driving = False
        self._result: str | None = None

        # The lifecycles the controller delegates, each given the operations it uses.
        self.bodies = NetworkBodies(store.storage.objects, full=policy.full)
        """The bodies of the attempt's network records: stored, or retained until a
        restore list stores them (S7 7.6.1 item 7)."""
        self.captures = Captures(
            store, attempt_id, pool, self.bodies, network, full=policy.full
        )
        """The attempt's captures, with their replay and restore lists."""
        self.catch_up = CatchUpRunner(
            store=store,
            attempt_id=attempt_id,
            policy=policy,
            policy_of=self._policy,
            pool=pool,
            slots=self.slots,
            dynamic_instances=self.dynamic_instances,
            captures=self.captures,
            bodies=self.bodies,
            network=network,
            journal=self._journal,
            launch=self._launch_host,
            terminate=self._terminate,
        )
        """Catch up each failed instance on a fresh host (S10 10.6)."""

    # Journal ----------------------------------------------------------------------

    def _journal(self, records: Sequence[Record]) -> int:
        sequence = self.store.append(self.attempt_id, records)
        if self.network is not None:
            for record in records:
                if record.record_type == COMMIT:
                    self.network.last_commit = cast(
                        list[int], record.payload["position"]
                    )[0]
        if self.fold is not None:
            self.fold.note(records)
        return sequence

    def _evidence(self, evidence: Evidence) -> None:
        """Persist a component's evidence record before its receipt (S7 7.5.1).

        The record is stored as an object that the journal record owns, with
        its attached objects; it names its source (the instance: an untrusted
        claim), its execution (a failure record names a failed execution),
        the component evidence record (S2 2.8).
        """
        cited_object = self.store.put_json(evidence.record, EVIDENCE_MEDIA)
        self._journal(
            [
                Record(
                    EVIDENCE,
                    {
                        "instance": evidence.instance,
                        "execution": evidence.execution,
                        "sequence": evidence.sequence,
                        "tag": evidence.tag,
                        "record": cited_object_doc(cited_object),
                        "object_pointers": list(evidence.object_pointers),
                    },
                )
            ]
        )

    @property
    def scheduler(self):  # noqa: ANN201 - the fold's scheduler
        assert self.fold is not None
        return self.fold.scheduler

    def _policy(self, name: str) -> InstancePolicy:
        group = cast(str | None, self.dynamic_instances.get(name, {}).get("group"))
        policy = self.policy.of(name, group)
        if name in self.not_deterministic:
            policy = replace(policy, deterministic=False)
        return policy

    def _launch_of(self, name: str) -> Launch:
        dynamic = self.dynamic_instances.get(name)
        policy = self._policy(name)
        if dynamic is not None:
            return Launch(
                name,
                self.attempt_id,
                policy.component,
                dynamic.get("config"),
                group=cast(str, dynamic["group"]),
                name=cast(str | None, dynamic.get("name")),
                add_time=cast(int | None, dynamic.get("add_time")),
                limits=policy.watchdog,
                listeners=self._listeners(name),
                listener_excluded_ports=()
                if self.network is None
                else self.network.pin_ports,
                trust=self._trust(name),
            )
        return Launch(
            name,
            self.attempt_id,
            policy.component,
            policy.config,
            limits=policy.watchdog,
            listeners=self._listeners(name),
            listener_excluded_ports=()
            if self.network is None
            else self.network.pin_ports,
            trust=self._trust(name),
        )

    def _listeners(self, name: str) -> tuple[int, ...]:
        return () if self.network is None else self.network.listeners(name)

    def _trust(self, name: str) -> str:
        """The CA certificate of an instance with routes, else nothing."""
        return (
            "" if self.network is None or not self._listeners(name) else self.network.ca
        )

    # Start --------------------------------------------------------------------------

    def _start_document(self) -> dict[str, object]:
        start = self.start_checkpoint
        if start is None:
            begin: dict[str, object] = {"kind": "fresh"}
        else:
            begin = {
                "kind": self.start_kind,
                "checkpoint": cited_object_doc(start.object),
                "name": start.checkpoint.name,
                "content_digest": start.content_digest,
            }
        return begin

    async def start(self) -> None:
        """Start the attempt: launch, then `initialize` or `restore`."""
        self.pool.attach(self.store.storage.objects, self._evidence)
        _, run = self.store.run()
        self.store.configure_durability(self.policy.durability)
        attempt = self.store.attempt(self.attempt_id)
        self._attach_views(attempt)
        document: dict[str, object] = {
            "run_id": self.run_id,
            "attempt": self.attempt_id,
            "start": self._start_document(),
            "lock_digest": self.lock_digest,
            "framework_version": __version__,
            "framework_digest": framework_digest(),
            "sources": attempt.get("sources", {}),
            "engineering": attempt.get("engineering", {}),
            "recording": self.policy.recording_document(),
            "durability": self.policy.durability,
            "failure_preset": self.policy.failure_preset,
            "component_versions": attempt.get("component_versions", {}),
            "containment": self.pool.containment_record().document
            or _debug_containment(self.spec),
            "acknowledged_effects": cast(
                Mapping[str, object], attempt.get("effects", {})
            ).get("acknowledged", []),
            "substitution_checks": attempt.get("substitution_checks", {}),
            "views": attempt.get("views", "all"),
        }
        if self.network is not None:
            if run["protect_data"]:
                for recording in self.network.recordings.values():
                    recording.private = True
            self.network.attach(
                self._network_record,
                self.bodies.body,
                self.bodies.spool if self.policy.full else None,
                select=self._recording_selected,
                on_recording_miss=self._wake.set,
            )
            await self.network.start()  # before any host, whose listeners it takes
        containment = dict(cast(Mapping[str, object], document["containment"]))
        network = containment.get("network")
        upstream_trust = self.network.mediator.upstream_trust if self.network else None
        if isinstance(network, Mapping) or upstream_trust is not None:
            containment["network"] = {
                **cast(Mapping[str, object], network or {}),
                "upstream_trust": upstream_trust,
            }
            document["containment"] = containment
        start = self.start_checkpoint
        if start is None:
            self._journal([Record(ATTEMPT_STARTED, document)])
            self.unstarted = {decl.name for decl in self.spec.instances}
            if await self._start_packages({}):
                await self._start_hosts()
        else:
            state = read_state(self.store, start.checkpoint)
            self.fold = Fold.from_state(
                self.spec, state, full=self.policy.full, keep=False
            ).track(
                _AttemptJournal(self.store, self.attempt_id),
                prior_commits=partial(
                    commits_before_start, self.store, start.checkpoint
                ),
            )
            document["state_digest"] = self.fold.digest()
            self._journal([Record(ATTEMPT_STARTED, document)])
            self.captures.started_from(start)
            self.unstarted = {
                name
                for name in self.scheduler.components
                if self.scheduler.status(name)
                in (ComponentStatus.LIVE, ComponentStatus.INITIALIZING)
            }
            if await self._start_packages(start.checkpoint.packages):
                await self._start_hosts()
        if self.state is AttemptState.RUNNING:
            self.store.update_attempt(self.attempt_id, {"state": "running"})

    async def _start_packages(self, kept: Mapping[str, object]) -> bool:
        """Start the network packages before any host, from the kept trees of a
        restore (S9 9.6.9 item 7); whether the hosts may start. A package that does not
        get ready is a launch failure, held or ended as a start failure is."""
        if self.packages is None or self.network is None:
            return True
        try:
            found = await self.packages.start(
                self.network, kept, self.store.storage.objects
            )
        except MediatorLost as lost:
            found = ("mediator", mediator_lost(self.network, lost))
        if found is None:
            return True
        name, refused = found
        self._act_hold_or_end(
            name,
            self._hold_decision(refused, resumable=False),
            None,
            None,
            kind="start",
        )
        return False

    def _attach_views(self, attempt: Mapping[str, object]) -> None:
        """Make the attempt's view store, if the hosts can emit views (S8)."""
        if not self.pool.emits_views:
            return
        setting = parse_views(str(attempt.get("views", "all")))
        timebase = 1
        if setting.mode == "sync":
            lock = cast(
                Mapping[str, int],
                self.store.get_json(cited_object_from(attempt["lock"])),
            )
            timebase = lock["timebase"]
        self.views = Views(
            attempt_directory(
                self.store.root.parent / VIEWS_DIRECTORY, self.attempt_id
            ),
            setting,
            timebase,
        )
        self.pool.attach_views(self.views.receive)

    async def _launch_host(
        self,
        name: str,
        directories: Mapping[str, CitedObjectReference] | None = None,
    ) -> Any:
        """Launch the host of `name`, with its snapshot directories written back first;
        the journal records what it claims to be (S5 5.15)."""
        host = await self.pool.launch(
            replace(self._launch_of(name), directories=directories or {})
        )
        if received := getattr(host, "credential_recipients", ()):
            _, run = self.store.run()
            tags = list(cast(list[str], run.get("tags", [])))
            recipients = list(
                cast(list[dict[str, str]], run.get("credential_recipients", []))
            )
            for recipient in received:
                if recipient not in recipients:
                    recipients.append(recipient)
            self.store.update_run(
                {
                    "tags": list(dict.fromkeys([*tags, "insecure_plaintext"])),
                    "credential_recipients": recipients,
                }
            )
        listeners = getattr(host, "listeners", None)
        if listeners and self.network is not None:
            try:
                await self.network.listen(name, listeners)
            except MediatorLost:
                pass  # the instance's first call finds the mediator lost
            finally:
                for listener in listeners.values():
                    listener.close()
        claim = getattr(host, "implementation", None)
        self._journal(
            [Record(HOST_STARTED, {"instance": name, "implementation": claim})]
        )
        return host

    async def _start_hosts(self) -> None:
        names = sorted(self.unstarted)
        results = await asyncio.gather(*(self._start_one(name) for name in names))
        failed = [
            (name, outcome)
            for name, outcome in zip(names, results, strict=True)
            if outcome is not None
        ]
        for name, outcome in failed:
            if isinstance(outcome, Refusal):
                # A start hold follows the preset like any hold: it expires under
                # `unattended` and ends the attempt under `strict`. A refused or
                # missing snapshot is not retried (S10 10.5 item 3, 10.6 item 6):
                # a resume would repeat the same refusal.
                self._act_hold_or_end(
                    name,
                    self._hold_decision(outcome, resumable=False),
                    None,
                    None,
                    kind="start",
                )
            else:
                await self._start_failure(name, outcome)
        if failed:
            return
        if self.fold is None:
            initial = {name: timers for name, timers in self._initial.items()}
            self.fold = Fold.fresh(
                self.spec, initial, full=self.policy.full, keep=False
            ).track(_AttemptJournal(self.store, self.attempt_id))
            self._journal(
                [
                    Record(
                        INITIALIZED,
                        {
                            "timers": {
                                name: encode_timers(initial[name])
                                for name in sorted(initial)
                            },
                            "state_digest": self.fold.digest(),
                        },
                    )
                ]
            )
        if self.hold is None:
            self.state = AttemptState.RUNNING

    async def _start_one(self, name: str) -> HostFailure | Refusal | None:
        """Launch one instance and initialize or restore it."""
        slot = self.slots.setdefault(name, Slot())
        start = self.start_checkpoint
        try:
            if start is None:
                slot.host = await self._launch_host(name)
                timers = await self.pool.initialize(slot.host, self.spec.start_time)
                self._initial[name] = tuple(timers)
            else:
                capture = start.checkpoint.components.get(name)
                if (
                    capture is not None
                    and capture.capture == "author"
                    and capture.snapshot is not None
                ):
                    slot.host = await self._launch_host(name, capture.directories)
                    entries = slot.stored.load(
                        self.store.storage.objects, capture.snapshot
                    )
                    tau = cast(
                        Mapping[str, object],
                        cast(Mapping[str, object], start.checkpoint.cut["components"])[
                            name
                        ],
                    )["tau"]
                    try:
                        answer = await self.captures.restore(
                            name,
                            slot.host,
                            entries,
                            cast(list[int], tau)[0],
                            start.checkpoint,
                        )
                    except MediatorGone as error:
                        answer = error.refusal
                    if isinstance(answer, Refusal):
                        await self._terminate(name)
                        return answer
                    if isinstance(answer, RestoreRefused) and answer.framework:
                        await self._terminate(name)
                        return Refusal(
                            "snapshot_unavailable",
                            f"restore of {name} from checkpoint {start.checkpoint.name}",
                            f"the framework could not supply an object of the snapshot "
                            f"to {name}: {answer.reason}",
                            UNAVAILABLE_FIX,
                            RefusalClass.ENGINEERING,
                        )
                    if isinstance(answer, RestoreRefused):
                        await self._terminate(name)
                        return Refusal(
                            "snapshot_refused",
                            f"restore of {name} from checkpoint {start.checkpoint.name}",
                            f"the component refused its snapshot: {answer.reason}",
                            "restore with a rebind to a version whose restore() "
                            "accepts it, or derive without the change it refuses",
                            RefusalClass.ENGINEERING,
                        )
                    slot.baseline = entries
                    slot.manifest = capture.snapshot
                else:
                    # Refused before the attempt was created (`snapshot_checks`).
                    return Refusal(
                        "snapshot_unavailable",
                        f"restore of {name} from checkpoint {start.checkpoint.name}",
                        f"{name} has no snapshot in the checkpoint; it can be "
                        "recovered only by catch-up inside its own run",
                        "add snapshot to the component",
                        RefusalClass.ENGINEERING,
                    )
        except HostFailure as failure:
            return failure
        self.unstarted.discard(name)
        return None

    async def _start_failure(self, name: str, failure: HostFailure) -> None:
        await self._terminate(name)
        failure_id = self._failure_record(name, failure, Phase.LAUNCH, None)
        decision = decide(
            self.policy,
            self._policy(name),
            Observed(name, failure.failure_class, Phase.LAUNCH, failure.validity),
        )
        self._act_hold_or_end(name, decision, failure_id, failure, kind="start")

    # Failures --------------------------------------------------------------------

    def _failure_record(
        self,
        name: str,
        failure: HostFailure,
        phase: Phase,
        request: CallRequest | None,
        execution: str | None = None,
    ) -> str:
        """Write the failure record before any recovery step (S7 7.13.2); `execution`
        is the failed execution of `request`, by default its own."""
        if failure.uncertain:
            self._uncertain_failures.add(name)
        self.failures += 1
        failure_id = f"{self.attempt_id}:failure-{self.failures}"
        position: dict[str, object] = {"failed_execution": None}
        inputs: list[str] = []
        if request is not None:
            position["failed_execution"] = execution or request.execution
            position["batch"] = pos(request.batch_position)
            inputs = [item.id for item in request.inputs]
        if self.fold is not None:
            position["last_commit"] = (
                pos(self.scheduler.tau(name))
                if name in self.scheduler.components
                else None
            )
        payload: dict[str, object] = {
            "failure": failure_id,
            "instance": name,
            "class": failure.failure_class,
            "finder": failure.finder,
            "phase": phase.value,
            "validity": failure.validity,
            "uncertain": failure.uncertain,
            "repeats": bool(failure.repeats),
            "code": failure.code,
            "message": failure.message,
            "detail": failure.detail,
            "diagnosis": failure.diagnosis,
            "inputs": inputs,
            "position": position,
        }
        # The end of the host's standard error is private diagnostic data: an object
        # that the failure record owns (role `log`), so that the hold can point to it.
        log = self.pool.host_log(name)
        if log is not None and log.stderr_tail:
            reference = self.store.put_json(
                {"exit_status": log.exit_status, "stderr_tail": list(log.stderr_tail)},
                LOG_MEDIA,
            )
            payload["log"] = cited_object_doc(reference)
            self._logs[failure_id] = (reference, log.stderr_tail)
        self._journal([Record(FAILURE, payload)])
        return failure_id

    async def _terminate(self, name: str) -> None:
        slot = self.slots.get(name)
        if slot is None or slot.host is None:
            return
        host, slot.host = slot.host, None
        slot.baseline = {}
        slot.stored.clear()
        try:
            await self.pool.terminate(host)
        except HostFailure:
            pass
        self._journal_outputs(name, "terminated")

    def _journal_outputs(self, name: str, reason: str) -> None:
        """The output directories that the pool read when the host of `name` ended (3.4.1)."""
        found = self.pool.output_directories(name)
        if found is None:
            return
        self._journal(
            [
                Record(
                    OUTPUT_DIRECTORIES,
                    {
                        "instance": name,
                        "reason": reason,
                        "directories": {
                            path: cited_object_doc(tree)
                            for path, tree in sorted(found.trees.items())
                        },
                        "refused": {
                            path: {"code": code, "message": message}
                            for path, (code, message) in sorted(found.refused.items())
                        },
                    },
                )
            ]
        )
        for path, (code, message) in sorted(found.refused.items()):
            self._output_notices.append(
                {
                    "code": "output_directory_refused",
                    "attempt": self.attempt_id,
                    "instance": name,
                    "path": path,
                    "reason": code,
                    "message": message,
                }
            )

    async def _on_failure(
        self,
        name: str,
        failure: HostFailure,
        phase: Phase,
        request: CallRequest,
        *,
        counted: bool = False,
        execution: str | None = None,
    ) -> None:
        """`execution` is the failed execution when it is a retry of `request`."""
        # The host is ended first, so that its standard error can be stored with the
        # failure record; the record is still written before any retry or hold.
        await self._terminate(name)
        failed = execution or request.execution
        failure_id = self._failure_record(name, failure, phase, request, failed)
        if failure.failure_class == "protocol_violation" and not counted:
            self._journal(
                self.fold_required.violation(
                    name,
                    execution=failed,
                    kind="host",
                    detail=failure.message,
                )
            )
        base = base_execution(request.execution)
        decision = decide(
            self.policy,
            self._policy(name),
            Observed(
                name,
                failure.failure_class,
                phase,
                failure.validity,
                failure.uncertain,
                failure.retryable,
                failed,
                failure.repeats,
            ),
            retries=self.retries.get(base, 0),
            backoff_base=self.engineering.backoff_base,
        )
        if decision.action is Action.RETRY:
            self.retries[base] = decision.retry
            self._spawn_retry(
                name, request, decision.retry, decision.backoff, failure_id, failed
            )
            return
        self.open[name] = OpenCall(
            request,
            failure_id,
            self.call_sequence.get(name, 0),
            execution,
            resume_refusal=decision.reason
            if decision.action is Action.END or not decision.resumable
            else None,
        )
        self._act_hold_or_end(name, decision, failure_id, failure)

    def _act_hold_or_end(
        self,
        name: str,
        decision: Decision,
        failure_id: str | None,
        failure: HostFailure | None,
        *,
        kind: str = "failure",
    ) -> None:
        reason = decision.reason
        stored = self._logs.get(failure_id) if failure_id is not None else None
        if stored is not None:
            reason = replace(
                reason,
                fix=f"{reason.fix}; the end of the host's standard error is stored "
                f"with failure record {failure_id} (`awere read summary` shows it)",
            )
        if decision.action is Action.END:
            self._end_failed = (name, failure.failure_class if failure else "failure")
            self._hold_record(
                hold_document(
                    "end",
                    name,
                    failure_id,
                    reason,
                    resumable=False,
                    log=None if stored is None else stored[0],
                ),
                while_held=self.hold is not None,
            )
            self._wake.set()
            return
        deadline = (
            None
            if decision.hold_timeout is None
            else self.clock() + decision.hold_timeout
        )
        if decision.hold_timeout is not None:
            reason = replace(
                reason,
                fix=f"{reason.fix}; {_waits(decision.hold_timeout)}",
            )
        self._enter_hold(
            Hold(
                reason,
                name,
                failure_id,
                deadline,
                decision.hold_timeout,
                kind=kind,
                resumable=decision.resumable,
                log=None if stored is None else stored[0],
                log_lines=() if stored is None else stored[1],
            )
        )

    def _hold_record(
        self, document: Mapping[str, object], *, while_held: bool = False
    ) -> None:
        """Journal a `run.held` record; every one has the same members (S7 7.13).

        `while_held` is true for a hold or an end raised while an earlier hold is
        still the attempt's hold, which stays.
        """
        self._journal([Record(HOLD, {**document, "while_held": while_held})])

    def _enter_hold(self, hold: Hold) -> None:
        if self.hold is not None:
            # One hold at a time: the earlier reason stays; later ones are journaled.
            self._hold_record(hold.document(), while_held=True)
            return
        self._hold_record(hold.document())
        self.hold = hold
        self._expired = False
        self.state = AttemptState.HELD
        self.store.update_attempt(
            self.attempt_id, {"state": "held", "hold": hold.document()}
        )
        self._wake.set()

    @property
    def fold_required(self) -> Fold:
        assert self.fold is not None
        return self.fold

    # Retry and catch-up -------------------------------------------------------------

    def _spawn_retry(
        self,
        name: str,
        request: CallRequest,
        k: int,
        delay: float,
        failure_id: str,
        failed: str | None = None,
    ) -> None:
        task = asyncio.create_task(
            self._retry(name, request, k, delay, failure_id, failed)
        )
        self.tasks[task] = name

    async def _retry(
        self,
        name: str,
        request: CallRequest,
        k: int,
        delay: float,
        failure_id: str,
        failed: str | None = None,
    ) -> _Outcome:
        """The k-th retry of the call `request`; `failed` is the execution that
        failed, the call's own or an earlier retry's (by default the call's)."""
        failed = failed or request.execution
        if delay > 0:
            await self.sleep(delay)
        execution = retry_execution(request.execution, k)
        outcome = _Outcome(name, request, execution)
        slot = self.slots.setdefault(name, Slot())
        if slot.host is None:
            try:
                await self.catch_up.catch_up(name, self.call_sequence[name] - 1)
            except NoCatchUp as error:
                outcome.refusal = error.refusal
                return outcome
            except Diverged as error:
                outcome.diverged = error
                return outcome
            except CatchUpFailed as error:
                outcome.failure = error.failure
                outcome.phase = Phase.CATCH_UP
                return outcome
            except CatchUpRefused as error:
                outcome.refusal = snapshot_refused_reason(
                    name, error.reason, framework=error.framework
                )
                return outcome
            except MediatorGone as error:
                outcome.refusal = error.refusal
                return outcome
        self.retried += 1
        self._journal(
            [
                Record(
                    RETRY,
                    {
                        "execution": execution,
                        "failed": failed,
                        "retry": k,
                        "failure": failure_id,
                        "backoff": delay,
                    },
                )
            ]
        )
        serving = None
        if self._network_of(name) is not None:
            # S10 10.5 item 4: the resolved exchanges of the failed execution
            resolved = self.captures.exchanges(name).get(failed, [])
            serving = Serving(
                "retry",
                Occurrences.of(e for e in resolved if e.resolved),
                self.bodies.stored,
            )
        return await self._invoke(
            name, replace(request, execution=execution), outcome, serving
        )

    # Calls -------------------------------------------------------------------------

    def _network_of(self, name: str) -> NetworkAttempt | None:
        return serving(self.network, name)

    async def _invoke(
        self,
        name: str,
        request: CallRequest,
        outcome: _Outcome,
        serving: Serving | None = None,
    ) -> _Outcome:
        slot = self.slots[name]
        assert slot.host is not None
        if self.views is not None:
            self.views.begin(name, request.execution)  # its views are read from here
        network = self._network_of(name)
        if network is not None:
            try:
                await network.begin(name, request.execution, request.t, serving)
            except MediatorLost as lost:
                outcome.refusal = mediator_lost(network, lost)
                return outcome
        try:
            answer = await self.pool.call(slot.host, request, tag=None)
        except HostFailure as failure:
            outcome.failure = failure
            if network is not None:  # the fence, before the failure is handled
                try:
                    await network.end(name, request.execution, "failed")
                    fenced = network.fenced.pop(request.execution, None)
                    if fenced is not None:
                        _repeats(failure, fenced)
                except MediatorLost as lost:
                    outcome.failure = None
                    outcome.refusal = mediator_lost(network, lost)
            return outcome
        outcome.result = answer.result
        outcome.duration = answer.duration
        outcome.round_trip = answer.round_trip
        outcome.task_steps = answer.task_steps
        outcome.charge = answer.charge
        if network is not None:
            try:
                outcome.charge = await network.end(name, request.execution, "advanced")
                network.fenced.pop(request.execution, None)
            except MediatorLost as lost:
                outcome.result = None
                outcome.refusal = mediator_lost(network, lost)
        return outcome

    def _recording_selected(self, payload: Mapping[str, object]) -> None:
        self._journal([Record(RECORDING_SELECTED, payload)])

    def _network_record(self, payload: Mapping[str, object], durable: bool) -> None:
        """Journal one `run.network` record (S7 7.7.1), flushed at once when it is an
        intent or settles a live request to a `real` route (S7 7.7.1)."""
        if durable:
            self.store.storage.require_durable()
        self._journal([Record(NETWORK, payload)])
        self.bodies.journaled(payload)

    def _start_initializations(self) -> None:
        """Launch and initialize added dynamic instances (S3 3.8); not a dispatch."""
        for added in list(self.to_initialize):
            self.to_initialize.remove(added)
            task = asyncio.create_task(self._initialize_instance(added))
            self.init_tasks[task] = added

    def _can_call(self, name: str) -> bool:
        slot = self.slots.get(name)
        return (
            name not in self.fold_required.calls
            and name not in self.open
            and name not in self.unstarted
            and name not in self.lost
            and slot is not None
            and slot.host is not None
        )

    def _elapsed(self) -> dict[str, int]:
        """Publish measured-call progress from the host transport (S4 4.6.2)."""
        elapsed = {}
        for name, request in self.fold_required.calls.items():
            slot = self.slots.get(name)
            if not request.measured or slot is None or slot.host is None:
                continue
            progress = self.pool.elapsed(slot.host)
            if progress is not None:
                elapsed[name] = progress
        return elapsed

    def _bound_of(
        self, name: str, elapsed: Mapping[str, int] | None = None
    ) -> Position | None | Bound:
        """The bound of the next call of `name` under the engineering setting."""
        choice = self.engineering.bounds
        scheduler = self.scheduler
        if choice == "largest" or scheduler.declaration(name).duration.value == (
            "measured"
        ):
            return Bound.DEFAULT
        batch = scheduler.next_event(name)
        limit = scheduler.bound_limit(name, elapsed)
        assert batch is not None
        lowest = after(batch)
        if choice == "smallest":
            return lowest
        if limit is None:
            return Position(batch.t_ticks + 1, 0)
        middle = Position((batch.t_ticks + limit.t_ticks) // 2, 0)
        return min(max(middle, lowest), limit)

    def _eager_choice(
        self, elapsed: Mapping[str, int] | None = None
    ) -> tuple[str, Position] | None:
        """An eager call that the policy chooses now (S4 4.13), if any."""
        if self.engineering.eager != "threshold":
            return None
        candidates = [
            candidate
            for candidate in self.scheduler.eager_candidates(elapsed)
            if self._can_call(candidate.name)
        ]
        chosen = Threshold(self.engineering.eager_delta).select(candidates)
        return chosen[0] if chosen else None

    def _measured_deadline(
        self, view: GraphView, elapsed: Mapping[str, int]
    ) -> int | None:
        """First monotonic ns at which growing w alone could admit a waiting batch."""
        if not elapsed:
            return None
        waiting = {
            name: node.next_event
            for name, node in view.nodes.items()
            if node.next_event is not None and self._can_call(name)
        }
        if not waiting:
            return None
        last = max(waiting.values()).t_ticks
        clocks: dict[str, MeasuredClock] = {}
        high = 0
        for name, ticks in elapsed.items():
            batch = view.nodes[name].in_flight_batch
            if batch is None or batch.t_ticks + ticks > last:
                continue
            clock = self.pool.measuring(self.slots[name].host)
            if clock is not None:
                clocks[name] = clock
                high = max(high, clock.deadline_ns(last + 1 - batch.t_ticks))
        if not clocks:
            return None

        def admits(instant: int) -> bool:
            # Only probe the scheduler. Dispatch always samples the real w again.
            projected = dict(elapsed)
            for name, clock in clocks.items():
                projected[name] = clock.ticks_at(instant)
            return any(name in waiting for name in self.scheduler.callable(projected))

        # All paths are monotone and never decrease a position. Once every
        # growing term is beyond the latest batch, only fixed blockers remain.
        # Bisect the same strict test used for dispatch, including X, R, sampling
        # and concurrency limits. A frozen measurement never arms another wake.
        if not admits(high):
            return None
        # A direct path to the only waiter often unlocks on this last tick.
        if not admits(high - 1):
            return high
        low = min(c.deadline_ns(elapsed[n] + 1) for n, c in clocks.items()) - 1
        while high - low > 1:
            middle = (low + high) // 2
            if admits(middle):
                high = middle
            else:
                low = middle
        return high

    def _dispatch(self) -> int | None:
        """Dispatch ready work and return the next measured wake, if any."""
        fold = self.fold_required
        while len(self.tasks) < self.engineering.workers:
            # Each call changes the safe times of the others: ask again. Nothing
            # changes the scheduler's state before the call, which uses the same view.
            elapsed = self._elapsed()
            view = self.scheduler.view(elapsed)
            ready = [
                name
                for name in self.scheduler.callable(view=view)
                if self._can_call(name)
            ]
            if ready:
                name = ready[0]
                made = fold.call(
                    name,
                    attempt=self.attempt_id,
                    bound=self._bound_of(name, elapsed),
                    elapsed=elapsed,
                    view=view,
                )
            elif (eager := self._eager_choice(elapsed)) is not None:
                name = eager[0]
                made = fold.call(
                    name, attempt=self.attempt_id, eager_bound=eager[1], elapsed=elapsed
                )
            else:
                return self._measured_deadline(view, elapsed)
            self.call_sequence[name] = (
                self._journal(made.records) - len(made.records) + 1
            )
            outcome = _Outcome(name, made.request, made.request.execution)
            task = asyncio.create_task(self._invoke(name, made.request, outcome))
            self.tasks[task] = name
        return None

    async def _initialize_instance(
        self, added: InstanceAdded
    ) -> Sequence[TimerSet] | HostFailure:
        name = added.instance
        slot = self.slots.setdefault(name, Slot())
        try:
            slot.host = await self._launch_host(name)
            return await self.pool.initialize(slot.host, added.add_time)
        except HostFailure as failure:
            return failure

    async def _complete(self, outcome: _Outcome) -> None:
        name = outcome.name
        fold = self.fold_required
        bodies = self.bodies.call_ended(outcome.execution)
        if self.views is not None and (
            outcome.diverged is not None
            or outcome.refusal is not None
            or outcome.failure is not None
        ):
            self.views.discard(name)  # a failed execution leaves no views (S8 8.2)
        if outcome.diverged is not None:
            self.not_deterministic.add(name)
            self.store.update_attempt(
                self.attempt_id, {"not_deterministic": sorted(self.not_deterministic)}
            )
            reason = diverged_reason(name, outcome.diverged)
            self.open[name] = OpenCall(
                outcome.request,
                "",
                self.call_sequence.get(name, 0),
                resume_refusal=reason,
            )
            self._act_hold_or_end(
                name,
                self._hold_decision(reason, resumable=False),
                None,
                None,
                kind="diverged",
            )
            return
        if outcome.refusal is not None:
            self.open[name] = OpenCall(
                outcome.request,
                "",
                self.call_sequence.get(name, 0),
                resume_refusal=outcome.refusal,
            )
            self._act_hold_or_end(
                name, self._hold_decision(outcome.refusal, resumable=False), None, None
            )
            return
        if outcome.failure is not None:
            await self._on_failure(
                name,
                outcome.failure,
                outcome.phase,
                outcome.request,
                execution=outcome.execution,
            )
            return
        assert outcome.result is not None
        offer = fold.offer(
            name,
            outcome.result,
            execution=outcome.execution,
            measured_duration=outcome.duration,
            elapsed=self._elapsed(),
            charge=outcome.charge,
            round_trip=outcome.round_trip,
            task_steps=outcome.task_steps,
        )
        last = self._journal(offer.records)
        if offer.commit is None:
            assert offer.violation is not None
            violation = offer.violation
            if self.views is not None:
                self.views.discard(name)
            await self._on_failure(
                name,
                HostFailure(
                    "protocol_violation",
                    f"{violation.kind.value}: {violation.detail}",
                    finder="framework",
                ),
                Phase.CALL,
                outcome.request,
                counted=True,
                execution=outcome.execution,
            )
            return
        self.open.pop(name, None)
        self.captures.committed(name)
        if bodies and outcome.task_steps and len(outcome.task_steps) == 1:
            # Its exchanges may belong to an open task's restore list (`Captures.task_list`).
            self.bodies.task_ran(name, bodies)
        if self.views is not None:
            # The commit record leads its records: its views are queued with its stamp.
            position = offer.commit.position
            self.views.commit(
                name,
                outcome.execution,
                (position.t_ticks, position.microstep),
                last - len(offer.records) + 1,
            )
        for added in offer.commit.added:
            self.dynamic_instances[added.instance] = {
                "group": added.group,
                "name": added.name,
                "config": added.config,
                "add_time": added.add_time,
            }
        self.to_initialize.extend(offer.commit.added)

    def _hold_decision(self, reason: Refusal, *, resumable: bool = True) -> Decision:
        """The decision for a hold the framework raises itself (not a failure).

        `resumable` is false for a hold that `resume` cannot lift (S10 10.5 item
        3, 10.6 item 6: a divergence or a refused snapshot is not retried).
        """
        if self.policy.failure_preset == "strict":
            return Decision(Action.END, reason)
        if self.policy.failure_preset == "unattended":
            timeout = 0.0 if self.policy.reality_bound else self.policy.hold_timeout
            return Decision(
                Action.HOLD, reason, hold_timeout=timeout, resumable=resumable
            )
        return Decision(Action.HOLD, reason, resumable=resumable)

    # The loop ----------------------------------------------------------------------

    async def run(self) -> str:
        """Drive the attempt until it ends; return its end state.

        The end state is `succeeded` (an end condition of S4 4.12), `stopped`
        (a user stop) or `failed`.
        """
        await self._drive(None)
        assert self._result is not None
        return self._result

    @property
    def end_state(self) -> str | None:
        """`succeeded`, `stopped` or `failed` once the attempt ended, else None."""
        return self._result

    async def run_until_held(
        self, on_hold: Callable[[Hold], None] | None = None
    ) -> Hold | None:
        """Drive until the attempt holds (returning the hold) or ends (None).

        A hold that expires (`unattended`, S10 10.4) is not returned: it is the
        controller's to resolve, so driving goes on until the console resumes it
        or the deadline passes and the attempt ends as failed with a
        failure-boundary checkpoint. `on_hold` is called once for each hold,
        with the hold, when the attempt is held and idle.
        """
        announced: list[Hold] = []

        def settled() -> bool:
            hold = self.hold
            if hold is None or self._busy():
                return False
            if on_hold is not None and not any(hold is seen for seen in announced):
                announced.append(hold)
                on_hold(hold)
            return hold.deadline is None

        await self._drive(settled)
        return self.hold

    def abandon(self) -> None:
        """End a held attempt that nobody is left to resume as failed (S10 10.4).

        The end is a failure of the held instance with class `hold_abandoned`, after
        a failure-boundary checkpoint; it is not a user stop.
        """
        self._abandon = True
        self._wake.set()

    def _busy(self) -> bool:
        return bool(self.tasks or self.init_tasks)

    async def _drive(self, until: Callable[[], bool] | None) -> None:
        self._driving = True
        try:
            await self._loop(until)
        finally:
            self._driving = False

    async def _loop(self, until: Callable[[], bool] | None) -> None:
        while self.state is not AttemptState.ENDED:
            if await self._stop_for_recording_miss():
                return
            if until is not None and until():
                return
            if self.fold is not None:
                await self._advance_framework()
                if await self._stop_for_recording_miss():
                    return
                if self.state is AttemptState.ENDED:
                    return
                if self.scheduler.end is not None:
                    await self._finish("succeeded")
                    return
                self._close_departed()
            quiet = (
                self.state is not AttemptState.RUNNING
                or self._stop is not None
                or bool(self._checkpoint_requests)
                or self._end_failed is not None
            )
            if (
                self.state in (AttemptState.RUNNING, AttemptState.PAUSED)
                and self._end_failed is None
            ):
                self._start_initializations()
            deadline = None if quiet else self._dispatch()
            if not self._busy():
                if await self._idle():
                    continue
            await self._wait(deadline)

    def _deadline_passed(self) -> bool:
        hold = self.hold
        if hold is None or hold.deadline is None or self._resuming:
            return False
        if not self._expired and self.clock() >= hold.deadline:
            self._expired = True
            hold.resumable = False
            self._wake.set()
        return self._expired

    async def _idle(self) -> bool:
        """Act when nothing is in flight; return whether something happened."""
        if self.state is AttemptState.STARTING and self._resuming:
            # Startup is still opening hosts, which the stop or finish must close.
            return False
        if self._end_failed is not None:
            name, failure_class = self._end_failed
            await self._end_as_failed(name, failure_class)
            return True
        if self._stop is not None:
            await self._do_stop()
            return True
        if self._deadline_passed():
            await self._expire()
            return True
        if self._abandon and self.hold is not None and not self._resuming:
            await self._expire("hold_abandoned")
            return True
        if self._checkpoint_requests:
            requests, self._checkpoint_requests = self._checkpoint_requests, []
            try:
                published = await self._take_checkpoint(
                    "failure_boundary" if self.open else "on_demand"
                )
            except RunControlRefused as error:
                for future in requests:
                    future.set_exception(error)
            else:
                for future in requests:
                    future.set_result(published)
            return True
        if self.state is AttemptState.RUNNING and self.fold is not None:
            callable_now = self.scheduler.callable()
            if not callable_now:
                raise RuntimeError(
                    "nothing callable, nothing in flight and the run has not ended"
                )
            if self._eager_choice() is None and not any(
                self._can_call(name) for name in callable_now
            ):
                # Every callable component is without a host: hold instead of
                # waiting for ever; `resume` relaunches and catches them up.
                hostless = [
                    name
                    for name in callable_now
                    if name not in self.fold_required.calls
                    and name not in self.open
                    and name not in self.unstarted
                    and name in self.slots
                    and self.slots[name].host is None
                ]
                if hostless:
                    self.lost.update(hostless)
                    reason = Refusal(
                        "host_unavailable",
                        f"dispatch to {', '.join(hostless)}",
                        "the component has no host and nothing relaunches it",
                        "resume to relaunch it and catch it up to its last commit",
                        RefusalClass.ENGINEERING,
                    )
                    self._act_hold_or_end(
                        hostless[0], self._hold_decision(reason), None, None
                    )
                    return True
        return False

    async def _wait(self, deadline_ns: int | None) -> None:
        waits: list[asyncio.Future[Any]] = [*self.tasks, *self.init_tasks]
        wake = asyncio.ensure_future(self._wake.wait())
        timeout = (
            None
            if deadline_ns is None
            else max(0, deadline_ns - time.monotonic_ns()) / 1_000_000_000
        )
        if (
            self.hold is not None
            and self.hold.deadline is not None
            and not self._resuming
            and not self._deadline_passed()
        ):
            hold = max(0.0, self.hold.deadline - self.clock())
            timeout = hold if timeout is None else min(hold, timeout)
        try:
            done, _ = await asyncio.wait(
                [*waits, wake], timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            if not wake.done():
                wake.cancel()
        self._wake.clear()
        finished_inits = sorted(
            (t for t in self.init_tasks if t in done),
            key=lambda t: self.init_tasks[t].instance,
        )
        for init in finished_inits:
            if self.network is not None and self.network.recording_miss is not None:
                return
            added = self.init_tasks.pop(init)
            result = init.result()
            if isinstance(result, HostFailure):
                await self._terminate(added.instance)
                failure_id = self._failure_record(
                    added.instance, result, Phase.INITIALIZE, None
                )
                decision = decide(
                    self.policy,
                    self._policy(added.instance),
                    Observed(
                        added.instance,
                        result.failure_class,
                        Phase.INITIALIZE,
                        result.validity,
                    ),
                )
                self._pending_init[added.instance] = (added, decision)
                self._act_hold_or_end(
                    added.instance, decision, failure_id, result, kind="start"
                )
                continue
            self._journal(self.fold_required.initialize_instance(added, result))
        finished_calls = sorted(
            (t for t in self.tasks if t in done), key=lambda t: self.tasks[t]
        )
        for call in finished_calls:
            if self.network is not None and self.network.recording_miss is not None:
                return
            self.tasks.pop(call)
            await self._complete(call.result())

    def _close_departed(self) -> None:
        """Close the hosts of components that ended or were removed (S3 3.8).

        A dynamic instance is removed once its safe time reaches the removal
        position; it takes no further call, so its host is closed. A component
        that ended itself is closed the same way. Neither is captured again.
        """
        scheduler = self.scheduler
        for name, slot in sorted(self.slots.items()):
            if (
                slot.host is None
                or name in self.fold_required.calls
                or name in self.open
            ):
                continue
            status = scheduler.status(name)
            if status not in (ComponentStatus.ENDED, ComponentStatus.REMOVED):
                continue
            host, slot.host = slot.host, None
            slot.baseline = {}
            slot.stored.clear()
            reason = "removed" if status is ComponentStatus.REMOVED else "ended"
            task = asyncio.create_task(self._close_host(host, reason, name))
            self.closing.add(task)
            task.add_done_callback(self.closing.discard)

    async def _close_host(self, host: object, reason: str, name: str) -> None:
        await self._end_host(host, reason)
        self._journal_outputs(name, reason)
        if reason == "removed":
            self.slots.pop(name, None)

    async def _end_host(self, host: object, reason: str) -> None:
        try:
            await self.pool.close(host, reason)
        except HostFailure:
            await self.pool.terminate(host)

    async def _advance_framework(self) -> None:
        fold = self.fold_required
        # A scheduled capture can await a host. Check control transitions again
        # before stepping to the next event, which could end the run.
        while (
            self.state in (AttemptState.RUNNING, AttemptState.PAUSED)
            and self._stop is None
            and self._end_failed is None
            and (self.network is None or self.network.recording_miss is None)
        ):
            if self._scheduled_retry is not None:
                if self.state is AttemptState.PAUSED:
                    return
                try:
                    await self._take_checkpoint("scheduled", cut=self._scheduled_retry)
                except RunControlRefused:
                    return
                self._scheduled_retry = None
                continue
            event, records = fold.step(self._elapsed())
            if records:
                self._journal(records)
            if event is None:
                return
            if event.kind == "checkpoint":
                cut = cast(Mapping[str, object], records[0].payload["cut"])
                try:
                    await self._take_checkpoint("scheduled", cut=cut)
                except RunControlRefused:
                    # The capture failure holds the attempt; the checkpoint stays
                    # pending until it is published after the resume.
                    self._scheduled_retry = cut
                    return
            if fold.scheduler.end is not None:
                return

    # Checkpoints -------------------------------------------------------------------

    async def _capture(self, name: str) -> ComponentCapture:
        """The capture of `name` for a checkpoint: none without snapshots; its last
        one while its call is open and nothing was committed since; a component
        without a host is caught up to its last commit first (S10 10.3 item 4)."""
        policy = self._policy(name)
        if not policy.snapshot:
            return ComponentCapture("none")
        slot = self.slots[name]
        if (name in self.open or slot.host is None) and (
            kept := self.captures.unchanged(name)
        ) is not None:
            return kept
        if slot.host is None:
            # A failed component: catch a fresh host up to its last commit.
            stop = (
                self.open[name].sequence - 1
                if name in self.open
                else self.store.last_sequence(self.attempt_id)
            )
            try:
                blocked = self._automatic_catch_up_blockers(name)
                if blocked:
                    raise CatchUpRefused("; ".join(blocked), framework=True)
                await self.catch_up.catch_up(name, stop)
                self.lost.discard(name)
            except (
                NoCatchUp,
                Diverged,
                CatchUpFailed,
                CatchUpRefused,
                MediatorGone,
            ) as error:
                raise RunControlRefused(
                    Refusal(
                        "boundary_capture_required",
                        f"failure-boundary capture of {name}",
                        f"the failed component cannot be brought to its last commit: {error}",
                        "restore from an earlier checkpoint",
                        RefusalClass.ENGINEERING,
                    )
                ) from None
        assert slot.host is not None
        return await self.captures.capture(name, slot)

    async def _take_checkpoint(
        self, kind: str, *, cut: Mapping[str, object] | None = None
    ) -> Published:
        fold = self.fold_required
        excluded = sorted(self.open.values(), key=lambda c: c.request.execution)
        boundary = (
            fold.rebuild(frozenset(c.request.execution for c in excluded))
            if excluded
            else fold
        )
        components: dict[str, ComponentCapture] = {}
        try:
            for name in boundary.scheduler.components:
                status = boundary.scheduler.status(name)
                if status in (ComponentStatus.ENDED, ComponentStatus.REMOVED):
                    continue
                components[name] = await self._capture(name)
        except HostFailure as failure:
            # The capture failed: a failure of that component (S10 10.3 item 5),
            # decided as any failure is: a validity failure is never resumed.
            await self._terminate(name)
            failure_id = self._failure_record(name, failure, Phase.CAPTURE, None)
            if name not in self.open:
                self.lost.add(name)
            if failure.validity:
                decision = decide(
                    self.policy,
                    self._policy(name),
                    Observed(name, failure.failure_class, Phase.CAPTURE, True),
                )
            else:
                decision = self._hold_decision(
                    Refusal(
                        "capture_failed",
                        f"checkpoint {kind}",
                        f"a component failed while it was captured: {failure}",
                        "resume to retry the checkpoint, or restore from an earlier "
                        "checkpoint",
                        RefusalClass.ENGINEERING,
                    )
                )
            self._act_hold_or_end(name, decision, failure_id, failure, kind="capture")
            raise RunControlRefused(decision.reason) from None
        packages: Mapping[str, object] = {}
        if self.packages is not None and self.network is not None:
            packages = await self.packages.cut(self.network)  # S9 9.6.9 item 5
        sequence = self.store.last_sequence(self.attempt_id)
        number = self.published + 1
        attempt_number = self.attempt_id.rpartition("-")[2]
        published = make_checkpoint(
            self.store.put_json,
            run_id=self.run_id,
            attempt_id=self.attempt_id,
            name=f"cp-{attempt_number}-{number}",
            kind=kind,
            lock_digest=self.lock_digest,
            cut=cut_document(boundary, cut),
            state=boundary.state(),
            full=self.policy.full,
            components=components,
            recording=self.policy.recording_document(),
            excluded=[self._call_payload(c) for c in excluded],
            journal={
                "attempt": self.attempt_id,
                "sequence": sequence,
                "members": {
                    name: dict(value)
                    for name, value in sorted(self.dynamic_instances.items())
                    if name in components
                },
            },
            packages=packages,
        )
        record_sequence = self._journal([published_record(published)])
        if not excluded:
            fold.rebase()
        self.captures.published(published, record_sequence, components)
        self.published = number
        self.last_checkpoint = published
        return published

    def _call_payload(self, call: OpenCall) -> dict[str, object]:
        for _, record in self.store.iterate(self.attempt_id, call.sequence):
            if record.record_type == "run.called" and record.payload[
                "execution"
            ] == base_execution(call.request.execution):
                return dict(record.payload)
            break
        raise RuntimeError(f"the call record of {call.request.execution} is missing")

    # Commands ---------------------------------------------------------------------

    def pause(self) -> None:
        """Stop dispatching; calls in flight complete (S10 10.2). Pausing a paused
        attempt changes nothing.

        Raises:
            RunControlRefused: the attempt is held, has ended or has not started.
        """
        if self.state is AttemptState.ENDED:
            raise RunControlRefused(_ended("pause"))
        if self.state in (AttemptState.HELD, AttemptState.STARTING):
            raise RunControlRefused(
                Refusal(
                    "run_not_running",
                    "pause",
                    f"the attempt is {self.state.value}, and a pause stops a running "
                    "attempt",
                    "resume the hold, or wait until the attempt runs"
                    if self.state is AttemptState.HELD
                    else "wait until the attempt runs",
                    RefusalClass.ENGINEERING,
                )
            )
        if self.state is AttemptState.RUNNING:
            self.state = AttemptState.PAUSED
            self._journal([Record(PAUSED, {})])
            self.store.update_attempt(self.attempt_id, {"state": "paused"})
        self._wake.set()

    async def resume(self) -> None:
        """Continue a paused or held attempt.

        A hold after a failure retries the failed call (after catch-up); a start
        hold retries the launch or restore. A validity hold cannot be resumed.

        Raises:
            RunControlRefused: the hold is a validity hold, or nothing to resume.
        """
        if self.state is AttemptState.PAUSED:
            self.state = AttemptState.RUNNING
            self._journal([Record(RESUMED, {"from": "pause"})])
            self.store.update_attempt(self.attempt_id, {"state": "running"})
            self._wake.set()
            return
        hold = self.hold
        if self._resuming:
            raise RunControlRefused(
                Refusal(
                    "resume_in_progress",
                    "resume"
                    if hold is None
                    else f"resume of the hold on {hold.instance}",
                    "an earlier resume is still relaunching the held components",
                    "wait for it to finish",
                    RefusalClass.ENGINEERING,
                )
            )
        if hold is None:
            raise RunControlRefused(
                Refusal(
                    "run_not_resumable",
                    "resume",
                    "the attempt is neither paused nor held",
                    "none needed",
                    RefusalClass.ENGINEERING,
                )
            )
        if self._deadline_passed():
            raise RunControlRefused(
                Refusal(
                    "hold_not_resumable",
                    "resume",
                    "the hold expired at its deadline",
                    "restore from a checkpoint, or derive",
                    RefusalClass.ENGINEERING,
                )
            )
        if not hold.resumable:
            raise RunControlRefused(
                Refusal(
                    "hold_not_resumable",
                    f"resume of the hold on {hold.instance}",
                    "a validity failure is never retried, and a component without an "
                    "automatic catch-up path cannot be resumed: " + hold.reason.why,
                    hold.reason.fix,
                    hold.reason.refusal_class,
                )
            )
        self._check_resume_blockers()
        # While the components are relaunched, the hold does not expire: a resume
        # that has begun is finished first.
        self._resuming = True
        try:
            if not await self._relaunch_lost(hold):
                assert self.hold is not None
                raise RunControlRefused(self.hold.reason)
            # In-flight work can fail while a relaunch awaits a host.
            self._check_resume_blockers()
            self.hold = None
            order = {
                **hold.document(),
                "operator_reissues": [
                    call.failed or call.request.execution
                    for _, call in sorted(self.open.items())
                ],
            }
            self._journal([Record(RESUMED, {"from": "hold", "hold": order})])
            if self.unstarted:
                self.state = AttemptState.STARTING
                self.store.update_attempt(
                    self.attempt_id, {"state": "starting", "hold": None}
                )
                await self._start_hosts()
                if self.state is not AttemptState.RUNNING:
                    return
            self.state = AttemptState.RUNNING
            self.store.update_attempt(
                self.attempt_id, {"state": "running", "hold": None}
            )
            self.to_initialize[:0] = [added for added, _ in self._pending_init.values()]
            self._pending_init.clear()
            for name, call in sorted(self.open.items()):
                del self.open[name]
                base = base_execution(call.request.execution)
                k = self.retries.get(base, 0) + 1
                self.retries[base] = k
                self._spawn_retry(name, call.request, k, 0.0, call.failure, call.failed)
        finally:
            self._resuming = False
            self._wake.set()

    def _automatic_catch_up_blockers(self, name: str) -> list[str]:
        return no_catch_up_reasons(
            self._policy(name), uncertain=name in self._uncertain_failures
        )

    def _check_resume_blockers(self) -> None:
        members = (
            (name, decision.reason)
            for name, (_, decision) in self._pending_init.items()
            if decision.action is Action.END or not decision.resumable
        )
        calls = ((name, call.resume_refusal) for name, call in self.open.items())
        for name, reason in chain(members, calls):
            if reason is not None:
                raise RunControlRefused(
                    Refusal(
                        "hold_not_resumable",
                        f"resume of the hold on {name}",
                        reason.why,
                        reason.fix,
                        reason.refusal_class,
                    )
                )

        for name in sorted(self.lost - self.open.keys()):
            if blocked := self._automatic_catch_up_blockers(name):
                raise RunControlRefused(
                    Refusal(
                        "hold_not_resumable",
                        f"resume of the hold on {name}",
                        "; ".join(blocked),
                        "restore from a checkpoint, or derive",
                        RefusalClass.ENGINEERING,
                    )
                )

    async def _relaunch_lost(self, hold: Hold) -> bool:
        """Relaunch the components a failed capture left without a host and catch
        them up to their last commit; whether all are back (S10 10.3, 10.6).

        A failure leaves the hold in place, replaced by the reason of the failure
        (a failure or divergence during catch-up is not retried, S10 10.6).
        """
        for name in sorted(self.lost - self.open.keys()):
            reason: Refusal
            kind = "failure"
            try:
                await self.catch_up.catch_up(
                    name, self.store.last_sequence(self.attempt_id)
                )
            except NoCatchUp as error:
                reason = error.refusal
            except Diverged as error:
                self.not_deterministic.add(name)
                self.store.update_attempt(
                    self.attempt_id,
                    {"not_deterministic": sorted(self.not_deterministic)},
                )
                reason = diverged_reason(name, error)
                kind = "diverged"
            except CatchUpFailed as error:
                self._failure_record(name, error.failure, Phase.CATCH_UP, None)
                reason = Refusal(
                    "catch_up_failed",
                    f"catch-up of {name}",
                    "a failure during catch-up is not retried (S10 10.6): "
                    f"{error.failure}",
                    "restore from a checkpoint, or derive",
                    RefusalClass.ENGINEERING,
                )
            except CatchUpRefused as error:
                reason = snapshot_refused_reason(
                    name, error.reason, framework=error.framework
                )
            except MediatorGone as error:
                reason = error.refusal
            else:
                self.lost.discard(name)
                continue
            self.hold = None
            self._enter_hold(
                Hold(
                    reason,
                    name,
                    hold.failure,
                    hold.deadline,
                    hold.timeout,
                    kind=kind,
                    resumable=False,
                )
            )
            return False
        return True

    async def checkpoint(self) -> Published:
        """An on-demand checkpoint: an immediate mixed-time cut (S4 4.11.2).

        Dispatch stops and calls in flight complete. While held, it is a
        failure-boundary checkpoint without the failed calls (S10 10.3 item 4).
        """
        if self.state is AttemptState.ENDED:
            raise RunControlRefused(_ended("checkpoint"))
        if self.fold is None or self.state is AttemptState.STARTING:
            raise RunControlRefused(
                Refusal(
                    "checkpoint_unavailable",
                    "checkpoint",
                    "the attempt has no consistent starting state yet",
                    "complete startup before requesting a checkpoint",
                    RefusalClass.ENGINEERING,
                )
            )
        future: asyncio.Future[Published] = asyncio.get_running_loop().create_future()
        self._checkpoint_requests.append(future)
        self._wake.set()
        if not self._running_loop():
            await self._drive(lambda: future.done())
        return await future

    def _running_loop(self) -> bool:
        return self._driving

    def stop(self, *, now: bool = False) -> None:
        """End the attempt with "user stop" (S10 10.2).

        `stop` waits for the calls in flight. `stop --now` terminates the hosts
        of the calls in flight; those calls are left out of the end state, a
        failure-boundary cut. Neither takes a checkpoint.
        """
        self._stop = "now" if now else "stop"
        if now:
            for task, name in list(self.tasks.items()):
                task.cancel()
                self.tasks.pop(task)
                self._cancelled.append(task)
                request = self.fold_required.calls.get(name)
                if request is not None:
                    self.open[name] = OpenCall(
                        request, "stop --now", self.call_sequence.get(name, 0)
                    )
        self._wake.set()

    def inspect(self) -> Status:
        """The status: frontier, holds, pending ends, violations (S10 10.2)."""
        if self.fold is None:
            return Status(
                self.attempt_id, self.state.value, None, {}, (), (), (), {}, 0, (), None
            )
        scheduler = self.scheduler
        state = scheduler.state(include_flights=True)
        components = cast(Mapping[str, Mapping[str, object]], state["components"])
        end = scheduler.end
        holds = () if self.hold is None else (self.hold.document(),)
        return Status(
            attempt=self.attempt_id,
            state=self.state.value,
            frontier=pos(frontier(scheduler.view())),
            tau={name: pos(scheduler.tau(name)) for name in scheduler.components},
            in_flight=scheduler.in_flight(),
            holds=holds,
            pending_ends=tuple(e.to_json() for e in scheduler.pending_ends),
            violations={
                name: cast(int, value["violations"])
                for name, value in sorted(components.items())
                if value["violations"]
            },
            retried=self.retried,
            not_deterministic=tuple(sorted(self.not_deterministic)),
            end=None if end is None else end.to_json(),
        )

    # Ending ------------------------------------------------------------------------

    async def _expire(self, failure_class: str = "hold_expired") -> None:
        hold = self.hold
        assert hold is not None
        # The hold ends with the attempt: nothing can resume it now.
        hold.resumable = False
        self.store.update_attempt(self.attempt_id, {"hold": hold.document()})
        if failure_class == "hold_expired":
            self._journal([Record(HOLD_EXPIRED, {"hold": hold.document()})])
        else:
            self._hold_record(
                hold_document(
                    "abandoned",
                    hold.instance,
                    hold.failure,
                    hold.reason,
                    resumable=False,
                    log=hold.log,
                )
            )
        checkpoint: str | None = None
        if self.fold is not None:
            try:
                checkpoint = (
                    await self._take_checkpoint("failure_boundary")
                ).checkpoint.name
            except RunControlRefused as error:
                self._hold_record(
                    hold_document(
                        "boundary_refused",
                        hold.instance,
                        hold.failure,
                        error.refusal,
                        resumable=False,
                    )
                )
        name = hold.instance or "framework"
        await self._end_as_failed(name, failure_class, checkpoint=checkpoint)

    async def _stop_for_recording_miss(self) -> bool:
        network = self.network
        if network is None or (miss := network.recording_miss) is None:
            return False
        request = self.fold_required.calls[miss.source]
        self.stop(now=True)
        for task in self.init_tasks:
            task.cancel()
        await asyncio.gather(*self.init_tasks, return_exceptions=True)
        self.init_tasks.clear()
        # Discard in-flight calls after the mediator closes the missed lookup.
        await asyncio.gather(*(self._terminate(name) for name in self.slots))
        if self.views is not None:
            for name in self.open:
                self.views.discard(name)
        await self._fence_cancelled("abort")
        self._failure_record(
            miss.source,
            HostFailure(
                "component_error",
                miss.detail,
                finder="framework",
                code="recording_miss",
                retryable=False,
                validity=True,
            ),
            Phase.CALL,
            request,
            miss.execution,
        )
        self.hold = None
        await self._end_as_failed(miss.source, "recording_miss")
        return True

    async def _end_as_failed(
        self, name: str, failure_class: str, *, checkpoint: str | None = None
    ) -> None:
        if self.fold is not None and self.scheduler.end is None:
            excluded = [c.request.execution for c in self.open.values()]
            self._journal(
                self.fold_required.fail(name, failure_class, excluded=excluded)
            )
        await self._finish("failed", checkpoint=checkpoint)

    async def _do_stop(self) -> None:
        if self.fold is not None and self.scheduler.end is None:
            excluded = [c.request.execution for c in self.open.values()]
            for call in self.open.values():
                await self._terminate(call.request.component)
            # The fence of each call that `stop --now` cancelled, before the stop
            # record (S7 7.7.1 item 3): no intent of theirs stays open.
            await self._fence_cancelled("stop")
            self._journal(self.fold_required.stop(excluded=excluded))
        await self._finish("stopped")

    async def _fence_cancelled(self, cause: str) -> None:
        """Await the cancelled call tasks, then fence each execution they left open."""
        cancelled, self._cancelled = self._cancelled, []
        if cancelled:
            await asyncio.gather(*cancelled, return_exceptions=True)
        if self.network is None:
            return
        try:
            await self.network.fence_open(cause)
        except MediatorLost as lost:
            mediator_lost(self.network, lost)

    async def _finish(self, state: str, *, checkpoint: str | None = None) -> None:
        for task in list(self.tasks):
            task.cancel()
            self._cancelled.append(task)
        self.tasks.clear()
        if self.closing:
            await asyncio.gather(*self.closing, return_exceptions=True)
        hosts = []
        for name, slot in sorted(self.slots.items()):
            if slot.host is not None:
                hosts.append((name, slot.host))
                slot.host = None
        # The hosts close together; their outputs are journaled in name order.
        closed = await asyncio.gather(
            *(self._end_host(host, state) for _, host in hosts),
            return_exceptions=True,
        )
        for (name, _), error in zip(hosts, closed, strict=True):
            if isinstance(error, BaseException):
                raise error
            self._journal_outputs(name, state)
        await self._fence_cancelled("abort")
        if self.packages is not None:
            await self.packages.shutdown()
        if self.network is not None:
            await self.network.shutdown()
        if self.views is not None:
            # Hosts are closed: every view is written before the end is recorded, so
            # a reader that follows the journal to its end has read them all.
            await asyncio.to_thread(self.views.close)
        end: EndRecord | None = None if self.fold is None else self.scheduler.end
        violations = {} if end is None else dict(end.violations)
        tags: list[str] = []
        if self.retried:
            tags.append(f"includes {self.retried} retried executions")
        self._journal(
            [
                Record(
                    ATTEMPT_ENDED,
                    {
                        "state": state,
                        "condition": None if end is None else end.condition,
                        "violations": violations,
                        "retried": self.retried,
                        "not_deterministic": sorted(self.not_deterministic),
                        "checkpoint": checkpoint,
                        "tags": tags,
                    },
                )
            ]
        )
        self.store.update_attempt(
            self.attempt_id,
            {
                "state": state,
                "end": None if end is None else end.to_json(),
                "violations": violations,
                "retried": self.retried,
                "tags": tags,
            },
        )
        changed = self.pool.check_code()
        _, run = self.store.run()
        retried = cast(int, run.get("retried_executions", 0)) + self.retried
        run_tags = [
            str(tag)
            for tag in cast(list[object], run.get("tags", []))
            if not str(tag).startswith("includes ")
        ]
        notices = list(cast(list[object], run.get("notices", [])))
        notices.extend(self._output_notices)
        for package_digest, paths in changed:
            # Changed code does not fail the run: it is recorded (S7B 7B.9).
            notices.append(
                {
                    "code": BUNDLE_MODIFIED,
                    "attempt": self.attempt_id,
                    "package_digest": package_digest,
                    "paths": list(paths),
                }
            )
        if changed and CODE_CHANGED_TAG not in run_tags:
            run_tags.append(CODE_CHANGED_TAG)
        if retried:
            run_tags.append(f"includes {retried} retried executions")
        self.store.update_run(
            {"retried_executions": retried, "tags": run_tags, "notices": notices}
        )
        self.store.storage.sync()
        self.state = AttemptState.ENDED
        self._result = state
        for future in self._checkpoint_requests:
            future.set_exception(RunControlRefused(_ended("checkpoint")))
        self._checkpoint_requests = []
        self.store.release()


def _ended(command: str) -> Refusal:
    return Refusal(
        "attempt_ended",
        command,
        "the attempt has ended",
        "restore or derive from one of its checkpoints",
        RefusalClass.ENGINEERING,
    )


def attempt_payload(
    *,
    lock: CitedObjectReference,
    spec: ScheduleSpec,
    policy: RunPolicy,
    engineering: AttemptEngineering,
    timebase: int,
    start: Mapping[str, object],
    sources: Mapping[str, str] | None = None,
    changes: Sequence[Mapping[str, object]] = (),
    component_versions: Mapping[str, Mapping[str, str]] | None = None,
    route_sources: Mapping[str, Mapping[str, str | None]] | None = None,
    effects: Mapping[str, object] | None = None,
    substitution_checks: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """The attempt record (S7 7.3.3, 7.12.1 item 2, S6 6.5). A lock with routes adds
    `route_sources`, each route's source mode, and a restore or derive
    `effects`, the acknowledged effects after its checkpoint (S7 7.13.5); with keys,
    `substitution_checks`, which `run.attempt_started` repeats (S9 9.8)."""
    document: dict[str, object] = {
        "lock": cited_object_doc(lock),
        "spec": spec_document(spec),
        "start": dict(start),
        "state": "starting",
        "sources": dict(sources or {}),
        "engineering": engineering.document(timebase),
        "recording": policy.recording_document(),
        "durability": policy.durability,
        "failure_preset": policy.failure_preset,
        "change_set": [dict(change) for change in changes],
        "component_versions": {
            name: dict(value)
            for name, value in sorted((component_versions or {}).items())
        },
    }
    if engineering.views != "all":
        document["views"] = parse_views(engineering.views).text
    if route_sources:
        document["route_sources"] = {
            k: dict(v) for k, v in sorted(route_sources.items())
        }
    if effects is not None:
        document["effects"] = dict(effects)
    if substitution_checks:
        document["substitution_checks"] = dict(sorted(substitution_checks.items()))
    return document
