"""Local runs: plan, launch and drive with persistence (S10, S7).

`start_local` plans a run spec, creates the run in a working store and starts
its first attempt with a `ProcessHosts` under the `RunController`; `restore_local`
starts a new attempt from a checkpoint, `derive_local` a new run from a
checkpoint of a working store and `derive_from_file` a new run from a contract
1.0 checkpoint file. `LocalRun.drive` runs the attempt until it ends or holds.
`run_local` does all of it for one run and returns its `RunResult`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from awere.attempt.changes import Change, policy_settings, replan_result
from awere.attempt.checkpoints import Checkpoint, Published, read_state
from awere.attempt.controller import RunController
from awere.attempt.evidence import EvidenceItem, read_evidence
from awere.attempt.history import run_trajectory
from awere.attempt.netrecovery import (
    absent_identities,
    network_records,
    route_sources,
)
from awere.attempt.policy import RunPolicy
from awere.attempt.preparation import (
    DeriveSource,
    Planned,
    PreparedDerive,
    PreparedRestore,
    RouteSources,
    ValueCheck,
    ValueRefused,
    begin_derive,
    begin_restore,
    claim_restore,
    derive_payload,
    derived_start,
    fresh_payload,
    prepare_derive,
    prepare_fresh,
    prepare_restore,
    record_refused_restore,
    restore_payload,
    start_run,
    store_source,
)
from awere.attempt.preparation import (
    journaled_engineering as run_journaled_engineering,
)
from awere.attempt.preparation import (
    latest_lock as latest_lock,
)
from awere.attempt.recordings import (
    RecordingObjects,
    ResolveRecording,
    binding,
    lock_recordings,
)
from awere.attempt.records import (
    FAILURE,
    INITIALIZED,
    Record,
)
from awere.attempt.store import (
    LOCK_MEDIA,
    RunStore,
    check_attempt_input,
    cited_object_from,
    preview_json,
    thaw,
)
from awere.attempt.trajectory_stream import count_trajectory
from awere.attempt.values import AttemptEngineering, Hold, RunControlRefused
from awere.base.canonical import JsonValue, canonical_bytes, require_canonical_json
from awere.base.duration import to_ticks
from awere.base.experiment_layout import CODE, RUN_SCHEMAS, STORE
from awere.base.generated import host_protocol_1 as wire
from awere.base.lock.manifest import Manifest
from awere.base.refusal import Notice, Refusal, Refused
from awere.base.refusing import refused
from awere.base.schema.compat import SchemaRef
from awere.base.schema.document import Schema, schema_from_value
from awere.base.schema.model import parse_version
from awere.base.schema.validate import ValidationError, find_objects, validate
from awere.export.checkpoint_file import MountedCheckpoint, open_checkpoint_file
from awere.launch.interface import Collected
from awere.launch.local import LocalProcessLauncher
from awere.localrun.hosts import ProcessHosts
from awere.localrun.network import network_attempt
from awere.localrun.options import AttemptOptions
from awere.localrun.packages import (
    PackageRunner,
    needed,
    package_models,
    package_ports,
    selected,
)
from awere.localrun.plan import (
    PackageResolver,
    PlanRefused,
    commit_components,
    lock_manifests,
    plan_run,
    release_support,
    run_policy,
    scheduler_spec,
)
from awere.lock.check_context import DeclaredName
from awere.lock.component_checks import PORT_UNCONNECTED
from awere.lock.lock import Lock
from awere.lock.resolver import ResolutionError
from awere.lock.runspec import EngineeringSettings
from awere.network.mediator import used_of
from awere.sandbox.planning import (
    PendingImage,
    PreparedContainment,
    SandboxRequest,
    begin_containment,
    check_probe_options,
    prepare_containment,
    prepare_package,
)
from awere.schedule.model import FRAMEWORK_SENDER, ScheduleSpec
from awere.schedule.records import EndRecord, Journal, Trajectory, end_from_document
from awere.schemas.pool import (
    SchemaPool,
    SchemaPoolError,
    carried_schemas,
    schema_refusal,
)
from awere.values.common import CitedObjectReference
from awere.values.keys import ExportKey


class LazyTrajectory:
    """The trajectory of an ended run, replayed from its store when first read.

    The replay verifies the journals (S7 7.5.1) and holds every record of the
    trajectory, so a run that does not read its trajectory does not pay for it.
    `counts` gives the number of batches and outputs without holding the
    trajectory (a replay in memory that does not grow with the run), unless it was
    read already."""

    __slots__ = ("_count", "_load", "_value")

    def __init__(
        self,
        load: Callable[[], Trajectory],
        count: Callable[[], tuple[int, int]] | None = None,
    ) -> None:
        self._load = load
        self._count = count
        self._value: Trajectory | None = None

    @classmethod
    def of(cls, trajectory: Trajectory) -> LazyTrajectory:
        """A trajectory that is known already."""
        lazy = cls(lambda: trajectory)
        lazy._value = trajectory
        return lazy

    @property
    def loaded(self) -> bool:
        return self._value is not None

    def get(self) -> Trajectory:
        if self._value is None:
            self._value = self._load()
        return self._value

    def counts(self) -> tuple[int, int]:
        """The numbers of batches and outputs of the trajectory."""
        if self._value is None and self._count is not None:
            return self._count()
        trajectory = self.get()
        return len(trajectory.batches), len(trajectory.outputs)


@dataclass
class RunResult:
    """What a local run left: its state, trajectory, evidence and logs."""

    state: str
    """`succeeded`, `failed`, `stopped` (a user stop, or the stop after a hold)."""
    lock: Lock
    notices: tuple[Notice, ...]
    stored: LazyTrajectory = field(repr=False, compare=False)
    """The trajectory, replayed when it is read (`trajectory`)."""
    end: EndRecord | None
    """The end record of the latest attempt, as the attempt recorded it."""
    evidence: list[EvidenceItem]
    failures: dict[str, wire.FailureBody]
    logs: dict[str, list[Collected]]
    """Private diagnostic logs of each host, credentials redacted (S5 5.2.1 item 5)."""
    hold: Hold | None = None
    """The hold that stopped the run, when it held instead of ending."""
    root: Path | None = None
    code_changed: tuple[Notice, ...] = ()
    """A `bundle_modified` notice for each package whose code changed while the
    latest attempt ran (the run record's notices of that attempt)."""

    @property
    def trajectory(self) -> Trajectory:
        """The trajectory of the run. The first read replays the journal."""
        return self.stored.get()

    def counts(self) -> tuple[int, int]:
        """The numbers of batches and outputs of the trajectory, without holding it
        in memory unless it was read already."""
        return self.stored.counts()

    def trajectory_json(self) -> str:
        """The trajectory and the end record as canonical JSON text."""
        return canonical_bytes(self.trajectory.to_json()).decode("utf-8")


@dataclass
class LocalRun:
    """One attempt of a local run: the controller, its pool and its store."""

    root: Path
    lock: Lock
    controller: RunController
    pool: ProcessHosts
    notices: tuple[Notice, ...] = ()
    hold: Hold | None = field(default=None)

    async def drive(self, on_hold: Callable[[Hold], None] | None = None) -> str | None:
        """Drive the attempt until it ends (its end state) or holds (None).

        A hold that expires is driven through to its expiry (`on_hold` is told
        of it); see `RunController.run_until_held`."""
        hold = await self.controller.run_until_held(on_hold)
        self.hold = hold  # None once a hold was resumed and the attempt went on
        return None if hold is not None else self.controller.end_state

    async def finish(self, *, stop: bool = True, abandon: bool = False) -> RunResult:
        """End a held attempt, close the store, report.

        The end is a user stop (when `stop`), or, with `abandon`, a held attempt
        that nobody is left to resume ends as failed (`RunController.abandon`)."""
        controller = self.controller
        if controller.end_state is None:
            if not stop:
                raise RuntimeError("the attempt has not ended")
            if abandon and controller.hold is not None:
                controller.abandon()
            else:
                controller.stop()
            await controller.run()
        state = controller.end_state
        assert state is not None
        notices = self.notices
        network = controller.network
        if network is not None:
            routes = cast(
                Mapping[str, Mapping[str, object]], self.lock.network.get("routes", {})
            )
            for key, route in sorted(routes.items()):
                mode, source = binding(route)
                if source is None:
                    continue
                created = source.get("created")
                date = (
                    datetime.fromtimestamp(created // 1_000_000_000, UTC)
                    .date()
                    .isoformat()
                    if type(created) is int
                    else "date unknown"
                )
                reused = network.reused.get(key, 0)
                message = (
                    f"{key}: {reused} replies reused from run {source['run']} ({date}),"
                    f" {network.live.get(key, 0)} live"
                    if mode == "cached"
                    else f"{key}: {reused} of {len(network.recordings[key].entries)}"
                    f" recorded replies from run {source['run']} ({date})"
                )
                notices += (Notice("recording_progress", message, (key,)),)
        controller.store.close()
        if self.pool.containment is not None:
            for copy in self.pool.containment.copies:
                copy.cleanup()
        return result_of(self.root, self.lock, notices, state, self.pool, self.hold)


def result_of(
    root: Path,
    lock: Lock,
    notices: tuple[Notice, ...],
    state: str,
    pool: ProcessHosts,
    hold: Hold | None = None,
) -> RunResult:
    """The result of a run whose latest attempt has ended. Its trajectory is not
    replayed here: the first read of `RunResult.trajectory` does it."""
    failures = dict(pool.failures)
    with RunStore(root / STORE, read_only=True) as store:
        attempts = store.attempts()
        last_id, last = attempts[-1]
        start = cast(Mapping[str, object], last["start"])
        started = start["kind"] != "fresh" or (
            next(store.iterate(last_id, only=(INITIALIZED,)), None) is not None
        )
        recorded = cast(Mapping[str, object] | None, last.get("end"))
        end = None if recorded is None else end_from_document(recorded)
        evidence = read_evidence(store)
        _, record = store.run()
        changed = code_notices(record.get("notices"), last_id)
        for _, failure in store.iterate(last_id, only=(FAILURE,)):
            if failure.payload.get("code") == "recording_miss":
                failures[str(failure.payload["instance"])] = wire.FailureBody(
                    class_="component_error",
                    finder="framework",
                    code="recording_miss",
                    message=str(failure.payload["message"]),
                )
    # A run whose hosts never started has an empty trajectory.
    stored = (
        LazyTrajectory(
            lambda: _replayed(root, len(attempts)),
            lambda: _counted(root, len(attempts)),
        )
        if started
        else LazyTrajectory.of(Trajectory.of(Journal(), None))
    )
    return RunResult(
        state=state,
        lock=lock,
        notices=notices,
        stored=stored,
        end=end,
        evidence=evidence,
        failures=failures,
        logs={name: list(logs) for name, logs in pool.logs.items()},
        hold=hold,
        root=root,
        code_changed=changed,
    )


class _Ended:
    """The first `count` attempts of a store: the run as its result saw it, whatever
    attempts a later restore or derive adds."""

    def __init__(self, store: RunStore, count: int) -> None:
        self.store = store
        self.objects = store.objects
        self.count = count

    def attempts(self) -> list[tuple[str, dict[str, object]]]:
        return self.store.attempts()[: self.count]

    def iterate(self, attempt_id: str, start: int = 1) -> Iterator[tuple[int, Record]]:
        return self.store.iterate(attempt_id, start)

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue:
        return self.store.get_json(cited_object)


def _replayed(root: Path, attempts: int) -> Trajectory:
    with RunStore(root / STORE, read_only=True) as store:
        return run_trajectory(_Ended(store, attempts))


def _counted(root: Path, attempts: int) -> tuple[int, int]:
    with RunStore(root / STORE, read_only=True) as store:
        counts, _ = count_trajectory(_Ended(store, attempts), ("batches", "outputs"))
    return counts["batches"], counts["outputs"]


def code_notices(recorded: object, attempt: str | None = None) -> tuple[Notice, ...]:
    """The `bundle_modified` notices of the run record's `notices` (of `attempt` only,
    when it is given), as notices: the package and attempt in the message, the
    changed paths as the subjects."""
    found: list[Notice] = []
    for item in recorded if isinstance(recorded, list) else []:
        if not isinstance(item, dict) or item.get("code") != "bundle_modified":
            continue
        if attempt is not None and item.get("attempt") != attempt:
            continue
        listed = item.get("paths")
        paths = tuple(
            str(path) for path in (listed if isinstance(listed, list) else [])
        )
        found.append(
            Notice(
                "bundle_modified",
                f"the code of the package {item.get('package_digest')} changed while"
                f" attempt {item.get('attempt')} ran it ({', '.join(paths)}); the run"
                ' is tagged "code changed during a run", and the next attempt unpacks'
                " fresh code",
                paths,
            )
        )
    return tuple(found)


def attempts_directory(root: Path, launcher: LocalProcessLauncher | None) -> Path:
    """Where the attempts of the run in `root` keep their directories: the hosts'
    and the mediator's scratch (S9 9.6.3)."""
    return root / "attempts" if launcher is None else launcher.base_directory


@dataclass(frozen=True, slots=True)
class PreparedLocal:
    planned: Planned
    hosts: ProcessHosts
    options: AttemptOptions
    schemas: list[Schema]
    containment: PreparedContainment
    package_sandboxes: bool
    package_images: list[PendingImage]
    network_listing: tuple[DeclaredName, ...]

    def not_checked(self) -> tuple[str, ...]:
        items = []
        pending = {
            plan.digest
            for plan in self.containment.plans.values()
            if isinstance(plan, PendingImage)
        } | {image.digest for image in self.package_images}
        items.extend(
            f"image {digest} (not installed; the start downloads it)"
            for digest in sorted(pending)
        )
        if self.package_sandboxes or any(
            isinstance(plan, PendingImage) or plan.level == "L2"
            for plan in self.containment.plans.values()
        ):
            items.extend(("sandbox backend availability", "containment probes"))
        if self.hosts.unchecked_credentials:
            items.append(
                "credential values ("
                + ", ".join(sorted(self.hosts.unchecked_credentials))
                + ")"
            )
        if (
            self.planned.lock.instances
            or self.planned.lock.dynamic_instances
            or self.package_sandboxes
        ):
            items.append("component startup")
        return tuple(items)

    def fetch_images(self) -> None:
        """Finish image-dependent checks before publishing or recording a start."""
        self.containment.fetch_images()
        for image in self.package_images:
            image.fetch()
        self.package_images.clear()

    def begin(self, root: Path) -> None:
        """Record schemas and probe the chosen containment before claiming the store."""
        hosts, options = self.hosts, self.options
        if options.before_launch is not None:
            options.before_launch(self.planned.lock)
        if options.launcher is None:
            hosts.launcher = LocalProcessLauncher(attempts_directory(root, None))
        hosts.spool = root / "spool"
        hosts.code = root / CODE
        _record_schemas(self.schemas, root)
        network = self.planned.network
        if network is not None:
            network.mediator.scratch_root = str(
                attempts_directory(root, options.launcher)
            )
        sandbox = options.sandbox or SandboxRequest()
        hosts.containment = begin_containment(
            self.planned.lock, sandbox, root, self.containment
        )
        if isinstance(hosts.packages, PackageRunner):
            hosts.packages.base = attempts_directory(root, options.launcher)


def prepare_local(
    lock: Lock,
    resolver: PackageResolver,
    root: Path,
    options: AttemptOptions,
    manifests: Mapping[str, Manifest],
    spec: ScheduleSpec,
    *,
    operation: str,
    policy: RunPolicy,
    notices: tuple[Notice, ...],
    check_value: ValueCheck | None = None,
    network_listing: tuple[DeclaredName, ...] = (),
    plan_only: bool = False,
    recording_objects: Mapping[str, RecordingObjects] | None = None,
) -> PreparedLocal:
    launcher = options.launcher
    sandbox = options.sandbox or SandboxRequest()
    check_probe_options(sandbox)
    imported = options.imported_experiment is not None
    if (
        imported
        and not options.allow_no_sandbox
        and any(
            item.isolation == "debug"
            for item in (*lock.instances.values(), *lock.dynamic_instances)
        )
    ):
        raise refused(
            "sandbox_required",
            "running an imported setup without a sandbox",
            "without a sandbox its code can read and change your files and access the network as you",
            "pass --allow-no-sandbox for this invocation if you trust the code",
        )
    if options.check_launch is not None:
        options.check_launch(lock)
    routes, refusals = route_sources(lock, operation, options.network_choice)
    if refusals:
        raise RunControlRefused(*refusals)
    absent = absent_identities(lock, routes)
    unchecked: set[str] | None = set() if plan_only else None
    schemas = resolved_schemas(lock, resolver, root)
    if operation == "restore":
        try:
            SchemaPool(root / RUN_SCHEMAS).plan(schemas, f"the run directory {root}")
        except SchemaPoolError as error:
            raise _schema_refused(error, root) from None
    hosts = ProcessHosts(
        lock=lock,
        resolver=resolver,
        launcher=launcher or LocalProcessLauncher(attempts_directory(root, None)),
        spool=root / "spool",
        code=root / CODE,
        credentials=options.credentials or {},
        absent=absent,
        unchecked_credentials=unchecked,
    )
    network = network_attempt(
        lock,
        manifests,
        spec,
        hosts.credentials,
        options.network_testing,
        attempts_directory(root, launcher),
        recording_objects,
        package_ports(lock, resolver),
        package_models(lock, resolver),
    )
    containment = prepare_containment(
        lock,
        manifests,
        sandbox,
        data_pool=resolver.data_view(),
        imported_experiment=options.imported_experiment,
        allow_path=options.allow_path,
        network=network.table if network is not None else None,
    )
    keys = needed(
        lock,
        {key: str(value["mode"]) for key, value in routes.items()},
    )
    package_images: list[PendingImage] = []
    if selected(lock):
        hosts.packages = PackageRunner(
            hosts,
            lock,
            sandbox,
            attempts_directory(root, launcher),
            allow_image_pull=not imported,
        )
        for key in keys:
            manifest = hosts.packages.manifest(key)
            plan = prepare_package(
                key,
                manifest,
                sandbox,
                ports=tuple(port.port for port in manifest.ports),
                trust=network is not None and network.table.terminates(),
                backends=containment.backends,
                allow_image_pull=not imported,
            )
            if isinstance(plan, PendingImage):
                package_images.append(plan)
    return PreparedLocal(
        Planned(lock, spec, policy, hosts, notices, check_value, network),
        hosts,
        options,
        schemas,
        containment,
        bool(keys),
        package_images,
        network_listing,
    )


def resolved_schemas(lock: Lock, resolver: PackageResolver, root: Path) -> list[Schema]:
    """Read and verify the schemas the attempt carries, by the lock's digests."""
    documents = []
    try:
        for key, digest in sorted(carried_schemas(lock.schemas).items()):
            schema_id, _, version = key.rpartition("@")
            ref = SchemaRef(schema_id, parse_version(version))
            try:
                schema = schema_from_value(resolver.schema(ref))
            except ResolutionError as error:
                raise SchemaPoolError(
                    error.code or "schema_unresolved",
                    str(error),
                    error.fix or "install the release that provides the schema",
                ) from None
            if schema.digest != digest:
                raise SchemaPoolError(
                    "schema_conflict",
                    f"{key} resolves to {schema.digest}, and the lock records {digest}",
                    "a published (id, version) never changes: import the document"
                    " the lock was planned with",
                )
            documents.append(schema)
    except SchemaPoolError as error:
        raise _schema_refused(error, root) from None
    return documents


def _schema_refused(error: SchemaPoolError, root: Path) -> Refused:
    return Refused(
        schema_refusal(
            error.code, f"recording the run's schemas in {root}", error.why, error.fix
        )
    )


def _record_schemas(documents: list[Schema], root: Path) -> None:
    try:
        SchemaPool(root / RUN_SCHEMAS).add(documents, f"the run directory {root}")
    except SchemaPoolError as error:
        raise _schema_refused(error, root) from None


def record_schemas(lock: Lock, resolver: PackageResolver, root: Path) -> None:
    _record_schemas(resolved_schemas(lock, resolver, root), root)


def _plan(
    document: object,
    resolver: PackageResolver,
    seed: int | None,
    launcher: LocalProcessLauncher | None = None,
) -> tuple[Lock, tuple[Notice, ...], dict[str, Manifest], EngineeringSettings]:
    """A run spec may name the internal launcher `peer` only for a launcher that serves
    it: the conformance suite's."""
    planned = plan_run(
        document,
        resolver,
        seed=seed,
        internal_launchers=launcher is not None and launcher.peers is not None,
    )
    if planned.lock is None:
        raise PlanRefused(planned.refusals)
    return (
        planned.lock,
        planned.notices,
        lock_manifests(planned.lock, resolver),
        planned.engineering,
    )


def spec_attempt_engineering(
    settings: EngineeringSettings, timebase: int
) -> AttemptEngineering:
    """The attempt settings a run spec asks for (S6 6.5): `eager_advance` and `workers`.

    `delta_min` becomes ticks of the lock's timebase, rounded up. The controller
    implements `never` and `threshold`; planning refuses `adaptive`.
    """
    eager = settings.eager_advance
    default = AttemptEngineering()
    workers = default.workers if settings.workers is None else settings.workers
    if eager.policy == "threshold":
        assert eager.delta_min is not None
        return AttemptEngineering(
            workers=workers,
            eager="threshold",
            eager_delta=to_ticks(eager.delta_min, timebase).ticks,
        )
    return AttemptEngineering(workers=workers)


async def start_local(
    document: object,
    resolver: PackageResolver,
    root: Path,
    *,
    run_id: str = "run",
    seed: int | None = None,
    engineering: AttemptEngineering | None = None,
    policy: RunPolicy | None = None,
    protect_data: bool = False,
    options: AttemptOptions = AttemptOptions(),
    resolve_recording: ResolveRecording | None = None,
) -> LocalRun:
    """Plan a run spec and start the run's first attempt in `root`.

    `engineering` defaults to the run spec's (`spec_attempt_engineering`); an explicit value
    overrides the spec."""
    lock, notices, _, settings = _plan(document, resolver, seed, options.launcher)
    lock, recordings = lock_recordings(lock, resolve_recording)
    return await start_planned(
        lock,
        notices,
        spec_attempt_engineering(settings, lock.timebase)
        if engineering is None
        else engineering,
        resolver,
        root,
        run_id=run_id,
        policy=policy,
        protect_data=protect_data,
        options=options,
        recording_objects=recordings,
    )


@dataclass(frozen=True, slots=True)
class PreparedFresh:
    local: PreparedLocal
    engineering: AttemptEngineering
    routes: RouteSources
    rerun_of: Mapping[str, object] | None
    inherited_tags: tuple[str, ...]
    recording_objects: Mapping[str, RecordingObjects]


def prepare_start(
    lock: Lock,
    notices: tuple[Notice, ...],
    engineering: AttemptEngineering,
    resolver: PackageResolver,
    root: Path,
    *,
    policy: RunPolicy | None = None,
    rerun_of: Mapping[str, object] | None = None,
    inherited_containment_tags: tuple[str, ...] = (),
    network_checks: Sequence[tuple[str, Mapping[str, str]]] = (),
    options: AttemptOptions = AttemptOptions(),
    network_listing: tuple[DeclaredName, ...] = (),
    plan_only: bool = False,
    recording_objects: Mapping[str, RecordingObjects] | None = None,
) -> PreparedFresh:
    operation = "run" if rerun_of is None else "rerun"
    manifests = lock_manifests(lock, resolver, publish=False)
    local = prepare_local(
        lock,
        resolver,
        root,
        options,
        manifests,
        scheduler_spec(lock),
        operation=operation,
        policy=policy or run_policy(lock, manifests),
        notices=notices,
        network_listing=network_listing,
        plan_only=plan_only,
        recording_objects=recording_objects,
    )
    routes = prepare_fresh(
        lock,
        local.planned.policy,
        operation,
        local.planned.network,
        options.network_choice,
        network_checks,
        local.hosts.unchecked_credentials,
    )
    return PreparedFresh(
        local,
        replace(engineering, views=options.views),
        routes,
        rerun_of,
        inherited_containment_tags,
        recording_objects or {},
    )


def check_fresh_input(prepared: PreparedFresh, run_id: str) -> None:
    authored = prepared.local.options.authored_input
    if authored is not None:
        planned = prepared.local.planned
        payload = fresh_payload(
            preview_json(planned.lock.to_document(), LOCK_MEDIA),
            planned.lock,
            planned.spec,
            planned.policy,
            prepared.engineering,
            prepared.routes,
            planned.network,
        )
        check_attempt_input(run_id, 1, payload, authored)


async def begin_start(
    prepared: PreparedFresh,
    root: Path,
    run_id: str,
    *,
    protect_data: bool = False,
    before_record: Callable[[], None] | None = None,
) -> LocalRun:
    local = prepared.local
    planned = local.planned
    lock, spec = planned.lock, planned.spec
    local.fetch_images()
    if (
        local.hosts.resolver.pool is None
        or local.hosts.resolver.pool.staging_directory is None
    ):
        commit_components(local.hosts.resolver)
    local.begin(root)
    controller = await start_run(
        root / STORE,
        run_id,
        lock,
        spec,
        planned.policy,
        local.hosts,
        engineering=prepared.engineering,
        protect_data=protect_data,
        rerun_of=prepared.rerun_of,
        inherited_containment_tags=prepared.inherited_tags,
        network=planned.network,
        routes=prepared.routes,
        authored_input=local.options.authored_input,
        before_record=before_record,
        recording_objects=prepared.recording_objects,
    )
    return LocalRun(root, lock, controller, local.hosts, planned.notices)


async def start_planned(
    lock: Lock,
    notices: tuple[Notice, ...],
    engineering: AttemptEngineering,
    resolver: PackageResolver,
    root: Path,
    *,
    run_id: str = "run",
    policy: RunPolicy | None = None,
    protect_data: bool = False,
    rerun_of: Mapping[str, object] | None = None,
    inherited_containment_tags: tuple[str, ...] = (),
    network_checks: Sequence[tuple[str, Mapping[str, str]]] = (),
    options: AttemptOptions = AttemptOptions(),
    recording_objects: Mapping[str, RecordingObjects] | None = None,
    before_record: Callable[[], None] | None = None,
) -> LocalRun:
    prepared = prepare_start(
        lock,
        notices,
        engineering,
        resolver,
        root,
        policy=policy,
        rerun_of=rerun_of,
        inherited_containment_tags=inherited_containment_tags,
        network_checks=network_checks,
        options=options,
        recording_objects=recording_objects,
    )
    return await begin_start(
        prepared, root, run_id, protect_data=protect_data, before_record=before_record
    )


async def run_local(
    document: object,
    resolver: PackageResolver,
    root: Path,
    *,
    run_id: str = "run",
    seed: int | None = None,
    engineering: AttemptEngineering | None = None,
    protect_data: bool = False,
    options: AttemptOptions = AttemptOptions(),
    resolve_recording: ResolveRecording | None = None,
) -> RunResult:
    """Plan, launch and run one logical run; a hold stops it (`RunResult.hold`)."""
    run = await start_local(
        document,
        resolver,
        root,
        run_id=run_id,
        seed=seed,
        engineering=engineering,
        protect_data=protect_data,
        options=options,
        resolve_recording=resolve_recording,
    )
    await run.drive()
    return await run.finish()


def store_lock(root: Path) -> Lock:
    with RunStore(root / STORE, read_only=True) as store:
        attempts = store.attempts()
        reference = attempts[-1][1]["lock"] if attempts else store.run()[1]["lock"]
        return Lock.from_document(store.get_json(cited_object_from(reference)))


def _value_check(
    lock: Lock, manifests: Mapping[str, Manifest], resolver: PackageResolver
) -> ValueCheck:
    """Checks a change value against the schema of the input port that receives it,
    as planning checks an injection of the run spec (S6A A.3 Options, S10 10.8 item 5)."""

    def check(instance: str, group: str | None, port: str, value: object) -> object:
        locked = lock.instances.get(instance)
        if locked is not None:
            component = locked.component
        else:
            found = next((g for g in lock.dynamic_instances if g.id == group), None)
            if found is None:
                return value
            component = found.component
        manifest = manifests.get(component.manifest)
        declared = None if manifest is None else manifest.port(port)
        if declared is None or declared.direction != "in":
            raise ValueRefused("", f"{port!r} is not an input port of {instance}")
        schema = schema_from_value(resolver.schema(declared.schema))
        try:
            found = find_objects(schema, cast(JsonValue, value))
            if found:
                raise ValueRefused(
                    found[0][0],
                    "an object reference where the schema declares an object; a "
                    "change carries plain data, and the reference would name no "
                    "object of the run (S5 5.7.2)",
                )
            return validate(schema, cast(JsonValue, value))
        except ValidationError as error:
            raise ValueRefused(error.pointer, error.reason) from None

    return check


def route_use(root: Path) -> list[tuple[str, str, int, int]]:
    """The live use of each route by each source that the attempts of the run in
    `root` recorded, where its `limits` count from (S9 9.6.2)."""
    if not (root / STORE).exists():
        return []
    with RunStore(root / STORE, read_only=True) as store:
        return used_of(
            payload
            for attempt, _ in store.attempts()
            for _, payload in network_records(store, attempt)
        )


@dataclass
class LocalPlanner:
    """Plans the attempt of a restore or derive with real hosts (S10 10.8).

    The change set is applied to the base lock and planned again (`replan`):
    the lock it records, its scheduling view, its policy and the process pool
    all come from that one lock. `planned` is the last attempt planned.
    """

    resolver: PackageResolver
    root: Path
    options: AttemptOptions = AttemptOptions()
    """The invocation's options, their credentials resolved for the base lock."""
    operation: str = "restore"
    local: PreparedLocal | None = None
    plan_only: bool = False

    def __call__(self, base: Lock, changes: Sequence[Change]) -> Planned:
        lock_manifests(base, self.resolver, publish=False)
        resolved = replan_result(base, changes, self.resolver, release_support())
        lock = resolved.lock
        assert lock is not None
        manifests = lock_manifests(lock, self.resolver, publish=False)
        self.local = prepare_local(
            lock,
            self.resolver,
            self.root,
            self.options,
            manifests,
            scheduler_spec(lock),
            operation=self.operation,
            policy=policy_settings(run_policy(lock, manifests), changes),
            notices=resolved.notices,
            network_listing=resolved.network,
            check_value=_value_check(lock, manifests, self.resolver),
            plan_only=self.plan_only,
        )
        if self.operation == "restore" and self.local.planned.network is not None:
            self.local.planned.network.mediator.used = route_use(self.root)
        return self.local.planned

    def unchecked(self) -> set[str] | None:
        return None if self.local is None else self.local.hosts.unchecked_credentials

    def fetch_images(self) -> None:
        assert self.local is not None
        self.local.fetch_images()

    def begin(self, root: Path) -> None:
        assert self.local is not None
        self.fetch_images()
        if self.resolver.pool is None or self.resolver.pool.staging_directory is None:
            commit_components(self.resolver)
        self.local.begin(root)

    def local_run(self, controller: RunController, root: Path) -> LocalRun:
        assert self.local is not None
        planned = self.local.planned
        notices = planned.notices
        start = controller.start_checkpoint
        if start is not None and any(n.code == PORT_UNCONNECTED for n in notices):
            state = read_state(controller.store, start.checkpoint)
            notices = _continuation_port_notices(notices, state)
        return LocalRun(
            root,
            planned.lock,
            controller,
            cast(ProcessHosts, planned.pool),
            notices,
        )


def _continuation_port_notices(
    notices: tuple[Notice, ...], state: Mapping[str, object]
) -> tuple[Notice, ...]:
    """Count injected inputs in the starting state, including placed derive changes."""
    components = cast(Mapping[str, Mapping[str, object]], state["components"])
    used = {
        (f"{name}.{item['port']}",)
        for name, component in components.items()
        for queue in ("pending", "held")
        for item in cast(list[Mapping[str, object]], component[queue])
        if item["sender"] == FRAMEWORK_SENDER
    }
    return tuple(
        n for n in notices if n.code != PORT_UNCONNECTED or n.subjects not in used
    )


async def restore_local(
    root: Path,
    checkpoint: str,
    resolver: PackageResolver,
    *,
    changes: Sequence[Change] = (),
    engineering: AttemptEngineering | None = None,
    options: AttemptOptions = AttemptOptions(),
    before_record: Callable[[], None] | None = None,
    protect_data: bool = False,
) -> LocalRun:
    """Start a new attempt of the run in `root` from a checkpoint (S10 10.8).

    The attempt runs the lock it records: the latest attempt's, with the change
    set applied and planned again. `engineering` defaults to the settings the
    latest attempt journaled; the views setting is the attempt's own (`options`,
    S8 8.2), not inherited."""
    store = RunStore(root / STORE)
    try:
        claim_restore(store, checkpoint)
        prepared = prepare_local_restore(
            store,
            checkpoint,
            resolver,
            root,
            changes,
            engineering,
            options,
            on_refused=lambda published, refusals: record_refused_restore(
                store, published, refusals
            ),
        )
        return await begin_local_restore(
            prepared,
            store,
            root,
            before_record=before_record,
            protect_data=protect_data,
        )
    except BaseException:
        store.close()
        raise


@dataclass(frozen=True, slots=True)
class LocalRestore:
    prepared: PreparedRestore
    planner: LocalPlanner
    engineering: AttemptEngineering
    changes: Sequence[Change]


def prepare_local_restore(
    store: RunStore,
    checkpoint: str,
    resolver: PackageResolver,
    root: Path,
    changes: Sequence[Change],
    engineering: AttemptEngineering | None,
    options: AttemptOptions,
    *,
    plan_only: bool = False,
    on_refused: Callable[[Published, Sequence[Refusal]], None] | None = None,
) -> LocalRestore:
    if engineering is None:
        attempts = store.attempts()
        engineering = (
            run_journaled_engineering(store, attempts[-1][1])
            if attempts
            else AttemptEngineering()
        )
    planner = LocalPlanner(
        resolver,
        root,
        options,
        operation="restore",
        plan_only=plan_only,
    )
    prepared = prepare_restore(
        store,
        checkpoint,
        planner,
        changes,
        options.network_choice,
        unchecked_credentials=planner.unchecked,
        on_refused=on_refused,
    )
    engineering = replace(engineering, views=options.views)
    if options.authored_input is not None:
        payload = restore_payload(
            preview_json(prepared.planned.lock.to_document(), LOCK_MEDIA),
            prepared,
            changes,
            engineering,
        )
        check_attempt_input(
            store.run()[0], len(store.attempts()) + 1, payload, options.authored_input
        )
    return LocalRestore(prepared, planner, engineering, changes)


async def begin_local_restore(
    local: LocalRestore,
    store: RunStore,
    root: Path,
    *,
    before_record: Callable[[], None] | None = None,
    protect_data: bool = False,
) -> LocalRun:
    local.planner.begin(root)
    controller = await begin_restore(
        store,
        local.prepared,
        local.changes,
        local.engineering,
        authored_input=local.planner.options.authored_input,
        before_record=before_record,
        protect_data=protect_data,
    )
    return local.planner.local_run(controller, root)


async def derive_local(
    source: Path,
    checkpoint: str,
    target: Path,
    run_id: str,
    resolver: PackageResolver,
    *,
    changes: Sequence[Change] = (),
    engineering: AttemptEngineering | None = None,
    options: AttemptOptions = AttemptOptions(),
) -> LocalRun:
    """Create a new run in `target` from a checkpoint of the run in `source`.

    `engineering` defaults to the settings that the checkpoint's attempt
    journaled."""
    with RunStore(source / STORE, read_only=True) as store:
        derived = store_source(store, checkpoint)
        if engineering is None:
            engineering = checkpoint_engineering(store, derived.published)
        return await derive_from_source(
            derived,
            target,
            run_id,
            resolver,
            changes=changes,
            engineering=engineering,
            options=options,
        )


def checkpoint_engineering(store: RunStore, published: Published) -> AttemptEngineering:
    """The engineering settings that a checkpoint's attempt journaled."""
    attempts = dict(store.attempts())
    return run_journaled_engineering(
        store, attempts.get(published.checkpoint.attempt_id, {})
    )


async def derive_from_file(
    path: Path,
    target: Path,
    run_id: str,
    resolver: PackageResolver,
    *,
    changes: Sequence[Change] = (),
    engineering: AttemptEngineering | None = None,
    key: ExportKey | None = None,
    options: AttemptOptions = AttemptOptions(),
) -> LocalRun:
    """Create a new run in `target` from a contract 1.0 checkpoint file (S7 7.4.5).

    An encrypted file needs its master `key`.

    The file is verified completely; its checkpoint, closure and lock seed the
    new run's store. The file carries no attempt, so `engineering` defaults to
    `AttemptEngineering()`.
    """
    with open_checkpoint_file(path, key) as mounted:
        return await derive_from_source(
            checkpoint_file_source(mounted),
            target,
            run_id,
            resolver,
            changes=changes,
            engineering=engineering,
            options=options,
        )


def checkpoint_file_source(mounted: MountedCheckpoint) -> DeriveSource:
    """The derive source of a mounted contract 1.0 checkpoint file."""
    objects = mounted.objects
    lock = Lock.from_document(
        thaw(require_canonical_json(objects.get_document(mounted.lock)))
    )
    checkpoint = Checkpoint.from_document(
        thaw(require_canonical_json(objects.get_document(mounted.checkpoint)))
    )
    return DeriveSource(
        objects,
        Published(checkpoint, mounted.checkpoint),
        lock,
        checkpoint.run_id,
        export_digest=mounted.source_export_root,
        protect_data=mounted.protect_data,
        substitution_checks=mounted.substitution_checks,
        containment_tags=mounted.containment_tags,
    )


async def derive_from_source(
    source: DeriveSource,
    target: Path,
    run_id: str,
    resolver: PackageResolver,
    *,
    changes: Sequence[Change] = (),
    engineering: AttemptEngineering | None = None,
    options: AttemptOptions = AttemptOptions(),
    before_record: Callable[[], None] | None = None,
    protect_data: bool = False,
) -> LocalRun:
    """Create a new run in `target` from any derive source (S7 7.4.5).

    The run records and runs the lock of the source checkpoint with the change
    set applied and planned again. `engineering` defaults to `AttemptEngineering()`;
    the views setting is the new run's own (`options`, S8 8.2).
    """
    local = prepare_local_derive(
        source, target, run_id, resolver, changes, engineering, options
    )
    return await begin_local_derive(
        local,
        target,
        run_id,
        before_record=before_record,
        protect_data=protect_data,
    )


@dataclass(frozen=True, slots=True)
class LocalDerive:
    source: DeriveSource
    prepared: PreparedDerive
    planner: LocalPlanner
    engineering: AttemptEngineering
    changes: Sequence[Change]


def prepare_local_derive(
    source: DeriveSource,
    target: Path,
    run_id: str | None,
    resolver: PackageResolver,
    changes: Sequence[Change],
    engineering: AttemptEngineering | None,
    options: AttemptOptions,
    *,
    plan_only: bool = False,
) -> LocalDerive:
    planner = LocalPlanner(
        resolver,
        target,
        options,
        operation="derive",
        plan_only=plan_only,
    )
    prepared = prepare_derive(
        source,
        run_id,
        planner,
        changes,
        options.network_choice,
        unchecked_credentials=planner.unchecked,
    )
    return LocalDerive(
        source,
        prepared,
        planner,
        replace(
            AttemptEngineering() if engineering is None else engineering,
            views=options.views,
        ),
        changes,
    )


def check_derive_input(local: LocalDerive, run_id: str) -> None:
    authored = local.planner.options.authored_input
    if authored is not None:
        lock = local.prepared.planned.lock
        start = derived_start(local.source, local.prepared, run_id, preview_json)
        payload = derive_payload(
            preview_json(lock.to_document(), LOCK_MEDIA),
            local.prepared,
            local.engineering,
            start,
        )
        check_attempt_input(run_id, 1, payload, authored)


async def begin_local_derive(
    local: LocalDerive,
    target: Path,
    run_id: str,
    *,
    before_record: Callable[[], None] | None = None,
    protect_data: bool = False,
) -> LocalRun:
    local.planner.begin(target)
    controller = await begin_derive(
        local.source,
        local.prepared,
        target / STORE,
        run_id,
        local.changes,
        local.engineering,
        authored_input=local.planner.options.authored_input,
        before_record=before_record,
        protect_data=protect_data,
    )
    return local.planner.local_run(controller, target)
