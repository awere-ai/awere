"""Hosts as local processes: the run controller's `Hosts` (S5, S4 4.15).

`ProcessHosts` launches every instance and dynamic instance with the local
launcher, completes the handshake under the launch watchdog (S5 5.2.3), sends
`credentials` and serves the lifecycle calls over host protocol 1.0. The bundle of each
package is unpacked once per attempt into a shared code directory with read-only
files and the data parts beside it. Unpacking verifies the package digest
(S5 5.2.1 item 3). The launcher places the data parts at each host's mounts. At the
end of the attempt `check_code` verifies unguarded code again and removes the unpack.

- every call is timed by its watchdog from the moment the request was fully
  written until its answer was fully read, without the framework's receipt
  latency (S4 4.15, S5 5.8 item 4); a call over its limit ends the connection
  with a `watchdog_timeout`;
- object transfers that make no progress within the `transfer_progress` limit
  end the connection with a `watchdog_timeout` (S5 5.10.2);
- objects that hosts send (output values, snapshot entries and pages) are
  stored in the run's object store, and objects the framework references
  (object inputs, restored entries) are served from it (S5 5.10);
- each output is checked against its port's schema before the scheduler sees
  it (S3 3.1, S5 5.14); a violation ends the connection;
- evidence goes to the run's journal through the controller's sink before its
  receipt, labelled for catch-up calls (S7 7.5.1, S10 10.6).

Failures become `HostFailure` with the class of S5 5.12.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import re
import socket
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import ClassVar, cast

from awere.attempt.hosts import (
    Answer,
    Captured,
    Containment,
    Evidence,
    EvidenceSink,
    HostFailure,
    HostLog,
    Launch,
    MeasuredClock,
    NetworkPackages,
    Outputs,
    Restored,
    RestoreRefused,
)
from awere.attempt.snapshots import Entries
from awere.attempt.views import ViewIn, ViewSink
from awere.base.filesystem import make_writable, remove_tree
from awere.base.generated import host_protocol_1 as wire
from awere.base.launch.bootstrap import Bootstrap, Connection
from awere.base.launch.declarations import declarations_from_manifest
from awere.base.lock.manifest import Manifest
from awere.base.protocol.connection import open_socket_streams
from awere.base.protocol.constants import FRAMEWORK_FEATURES, SUPPORTED_MINOR_MAX
from awere.base.protocol.errors import (
    CallSequenceError,
    ConnectionFailed,
    HandshakeRefused,
    ProtocolViolation,
)
from awere.base.protocol.handshake import FrameworkProfile
from awere.base.protocol.objects import check_port_value
from awere.base.protocol.redaction import Redactor
from awere.base.refusal import Refusal, RefusalClass
from awere.base.schema.document import schema_from_value
from awere.base.schema.model import Schema
from awere.directories.capture import Budget, capture_tree
from awere.directories.tree import DirectoryRefused, Publisher
from awere.launch.interface import (
    Collected,
    LaunchFailure,
    LaunchSpec,
    LocalLaunch,
    SandboxLaunch,
    within_launch_limit,
)
from awere.launch.local import LocalProcessLauncher
from awere.launch.unpack import CodeFile, changed_paths, unpack
from awere.localrun.component_pool import package_fix
from awere.localrun.credentials import credential_values
from awere.localrun.plan import PackageResolver
from awere.localrun.wire import (
    Converted,
    advance_body,
    converted,
    run_entries,
    sched_objects,
    sched_result,
    wire_snapshot,
)
from awere.lock.lock import Lock, LockedLaunch
from awere.package.inspection import (
    INSTALL_FIX,
    POOL_PREFIX,
    PackageError,
    is_pool_package,
)
from awere.package.inspection import package_digest as digest_package
from awere.protocol.framework import (
    CallRecord,
    CallResult,
    EvidenceRecord,
    FrameworkConnection,
    FrameworkHooks,
    ViewMessage,
)
from awere.protocol.store_backend import StoreObjectBackend
from awere.sandbox.planning import (
    ContainmentPlan,
    InstancePlan,
    binding_variables,
    package_data,
)
from awere.sandbox.planning import (
    placeholders as placeholders,
)
from awere.sandbox.profile import ReadOnlyData
from awere.schedule.model import CallRequest, TimerSet
from awere.values.common import CitedObjectReference
from awere.values.storage import ObjectStore

FRAME_LIMIT = 16 << 20
PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = SUPPORTED_MINOR_MAX
LOGS_KEPT = 4
LOG_TAIL_LINES = 20
"""Lines of a failed host's standard error that its failure record keeps (S5 5.2.1
item 5)."""
LOG_LINE_CHARS = 2000
_NOTICE = re.compile(r"(?:WARNING|INFO):\s")
"""The start of a line that Apptainer prints about its own work."""
"""Diagnostic logs kept per instance: those of its latest hosts."""
EXIT_GRACE_SECONDS = 0.5
"""How long a host whose connection failed is given to exit before it is ended."""
WATCH_STEP = 0.05
"""Seconds between two looks of a watchdog at a call that was not yet written."""


class PortSchemas:
    """The schemas of one component's output ports, for result conformance."""

    def __init__(self, manifest: Manifest, resolver: PackageResolver) -> None:
        self.ports: dict[str, tuple[Schema, bool]] = {}
        for port in manifest.ports:
            if port.direction != "out":
                continue
            schema = schema_from_value(resolver.schema(port.schema))
            # Planning refuses a schema without `root` for a port; were one to reach
            # here, its port still lists no objects (S5 5.7.2 item 2).
            self.ports[port.name] = (schema, schema.root is not None)

    def check(self, output: wire.Output) -> None:
        """A value conforms to its port's root type, and its `objects` are exactly
        the references at the positions where the schema declares an object, in
        pointer order (S5 5.5.2, 5.7.2, 5.14)."""
        known = self.ports.get(output.port)
        if known is None:
            return
        if not known[1]:
            if output.object_pointers:
                raise ProtocolViolation(
                    "output_objects_invalid",
                    f"the schema of the port {output.port!r} has no root and so "
                    "declares no object, but the output lists one",
                )
            return
        check_port_value(known[0], None, output)


class RunHooks(FrameworkHooks):
    """The runner's hooks for one host: result conformance and evidence."""

    def __init__(
        self,
        instance: str,
        schemas: PortSchemas,
        pool: ProcessHosts,
        views: Mapping[str, int] | None = None,
    ) -> None:
        self.instance = instance
        self.schemas = schemas
        self.pool = pool
        self.views = dict(views or {})
        """The view formats the manifest declares, with their versions."""
        self.tag: str | None = None

    def check_result(self, call: CallRecord, answer: object) -> None:
        """Values on a port conform to its schema (S3 3.1, S5 5.14). The timing
        checks of S4 4.5.5 follow in the scheduler, which also commits."""
        if isinstance(answer, wire.MessageAdvanced):
            for output in answer.body.outputs:
                self.schemas.check(output)

    def view(self, view: ViewMessage) -> None:
        """Hand the view to the run's view store; a format the manifest does not
        declare goes with version 0, which the store drops and counts (S8 8.2)."""
        sink = self.pool.views
        if sink is None:
            return
        sink(
            ViewIn(
                self.instance,
                view.execution,
                view.sequence,
                view.format,
                self.views.get(view.format, 0),
                view.sync,
                view.data,
                view.size,
                self.tag,
            )
        )

    async def evidence(self, evidence: EvidenceRecord) -> None:
        """Persist the record (its objects are complete) before the receipt."""
        sink = self.pool.evidence
        if sink is None:
            raise RuntimeError("attach the run's evidence sink first")
        sink(
            Evidence(
                self.instance,
                evidence.execution,
                evidence.sequence,
                evidence.record,
                sched_objects(evidence.record, evidence.object_pointers),
                self.tag,
            )
        )


@dataclass
class ProcessHost:
    """One started host: its launch, connection and the last capture."""

    launch: Launch
    manifest: Manifest
    handle: LocalLaunch
    connection: FrameworkConnection
    redactor: Redactor
    hooks: RunHooks
    captured: CallResult | None = None
    gone: bool = False
    baseline: Converted = field(default_factory=dict)
    """The run-control entries of the host's baseline, with their wire entries."""
    pending: Converted = field(default_factory=dict)
    """The same for the capture that waits for `captured_ok`."""
    credential_recipients: tuple[dict[str, str], ...] = ()
    secrets: tuple[bytes, ...] = ()
    """The credential values of this host, which no snapshot directory may hold."""

    @property
    def listeners(self) -> dict[int, socket.socket]:
        """The listeners of an instance with routes, for the mediator (S9 9.6.4)."""
        return dict(getattr(self.handle, "listeners", {}))

    @property
    def implementation(self) -> dict[str, str] | None:
        """The host's claim in its hello: the name and version of its implementation (S5 5.15)."""
        handshake = self.connection.handshake
        if handshake is None:
            return None
        claimed = handshake.hello.implementation
        return {"name": claimed.name, "version": claimed.version}


@dataclass
class ProcessHosts:
    """A `Hosts` of local processes for one run.

    Args:
        lock: the run's lock (timebase, launch settings, credentials, features).
        resolver: where the packages and manifests of the lock are.
        launcher: the local-process launcher.
        credentials: credential values by credential id; each host gets its granted needs.
        spool: a private directory for incoming object chunks.
    """

    lock: Lock
    resolver: PackageResolver
    launcher: LocalProcessLauncher
    spool: Path
    credentials: Mapping[str, str] = field(default_factory=dict, repr=False)
    absent: Collection[str] = ()
    """The route identities the invocation may leave absent, since only routes that
    cannot go live name them (`netrecovery.absent_identities`, S9 9.8)."""
    unchecked_credentials: set[str] | None = field(default=None, repr=False)
    logs: dict[str, list[Collected]] = field(default_factory=dict)
    """Private diagnostic logs of the latest hosts of each instance that ended
    (at most `LOGS_KEPT`), credentials redacted."""
    failures: dict[str, wire.FailureBody] = field(default_factory=dict)
    """The latest failure record of each instance (S5 5.12)."""
    objects: ObjectStore | None = None
    evidence: EvidenceSink | None = None
    on_measured_write: Callable[[], None] | None = field(default=None, init=False)
    views: ViewSink | None = None
    code: Path | None = None
    """Where the attempt's bundles are unpacked, one directory `sha256-<hex>` per
    package and its data parts in `sha256-<hex>.data` (default: `code` beside
    `spool`)."""
    containment: ContainmentPlan | None = None
    """What this machine gives each instance; None runs every host in `debug`."""
    packages: NetworkPackages | None = None
    """The attempt's network packages (`awere.localrun.packages.PackageRunner`)."""
    emits_views: ClassVar[bool] = True
    """Hosts send views (S8) to the sink of `attach_views`."""
    _fresh: dict[str, Collected] = field(default_factory=dict)
    _outputs: dict[str, Outputs] = field(default_factory=dict)
    _unpacked: dict[str, tuple[Path, Path, dict[str, CodeFile]]] = field(
        default_factory=dict
    )
    _unpacking: dict[str, asyncio.Lock] = field(default_factory=dict)
    _capturing: asyncio.Lock = field(default_factory=asyncio.Lock)
    """Hosts end together; their output directories are stored one at a time."""
    _unguarded: set[str] = field(default_factory=set)
    """The packages with a host outside a sandbox: only their code can change."""

    def __post_init__(self) -> None:
        self.credentials = credential_values(
            self.lock,
            self.credentials,
            self._position_prefixes(),
            self.absent,
            self.unchecked_credentials,
        )

    def _position_prefixes(self) -> list[tuple[str, str]]:
        """The `prefix` of each granted network need's position (S9 9.8)."""
        uses = [
            (f"instance {name}", instance.component.manifest, instance.credentials)
            for name, instance in sorted(self.lock.instances.items())
        ] + [
            (f"group {group.id}", group.component.manifest, group.credentials)
            for group in self.lock.dynamic_instances
        ]
        found = []
        for where, digest, granted in uses:
            try:
                manifest = self.resolver.manifest(digest)
            except KeyError:
                continue  # its launch fails (`launch_failure`)
            for name in manifest.network:
                for credential in name.credentials:
                    position = cast(Mapping[str, object], credential["position"])
                    prefix = position.get("prefix")
                    if credential["name"] in granted and isinstance(prefix, str):
                        found.append(
                            (
                                f"the prefix of the need {credential['name']} of {where}",
                                prefix,
                            )
                        )
        return found

    def attach(self, objects: ObjectStore, evidence: EvidenceSink) -> None:
        """Use the run's object store for the objects that hosts exchange, and
        its journal for their evidence (S7 7.5.1)."""
        self.objects = objects
        self.evidence = evidence

    def attach_views(self, sink: ViewSink) -> None:
        """Send the views that hosts emit to the attempt's view store (S8)."""
        self.views = sink

    # Launch ------------------------------------------------------------------------

    def _settings(self, launch: Launch) -> tuple[LockedLaunch, Mapping[str, str]]:
        """The locked launch spec and credential grants of an instance or of a
        dynamic instance (its group's, S6 6.3.3)."""
        if launch.group is not None:
            for group in self.lock.dynamic_instances:
                if group.id == launch.group:
                    return group.launch, group.credentials
            raise HostFailure(
                "launch_failure",
                f"no dynamic-instance group {launch.group!r} in the lock",
                finder="launcher",
                retryable=False,
            )
        instance = self.lock.instances[launch.instance]
        return instance.launch, instance.credentials

    async def _bundle(self, package_digest: str) -> tuple[Path, Path]:
        """The code directory of the package and the directory of its data parts:
        unpacked on first use in this attempt and verified against the package digest
        while they are unpacked.

        Raises:
            LaunchFailure: the package is missing, or is not what the lock says.
        """
        known = self._unpacked.get(package_digest)
        if known is not None:
            return known[0], known[1]
        lock = self._unpacking.setdefault(package_digest, asyncio.Lock())
        async with lock:
            known = self._unpacked.get(package_digest)
            if known is not None:
                return known[0], known[1]
            package = self.resolver.package_path(package_digest)
            if package is None:
                raise LaunchFailure(
                    Refusal(
                        "package_missing",
                        "the launch of an instance",
                        f"no package location is known for {package_digest}",
                        "resolve the component to a package directory",
                        RefusalClass.ENGINEERING,
                    )
                )
            root = self.code or self.spool.parent / "code"
            target = root / (POOL_PREFIX + package_digest.removeprefix("sha256:"))
            data = target.with_name(target.name + ".data")
            try:
                await asyncio.to_thread(remove_tree, target)
                await asyncio.to_thread(remove_tree, data)
                root.mkdir(parents=True, exist_ok=True)
                written = await asyncio.to_thread(
                    unpack, package, target, package_digest, data
                )
            except PackageError as error:
                raise _package_failure(package, package_digest, error) from None
            except OSError as error:
                raise LaunchFailure(
                    Refusal(
                        "package_unreadable",
                        f"the package at {package}",
                        f"its bundle cannot be unpacked: {error}",
                        "repair the package directory",
                        RefusalClass.ENGINEERING,
                    )
                ) from None
            self._unpacked[package_digest] = (target, data, written)
            return target, data

    def check_code(self) -> list[tuple[str, list[str]]]:
        """At the end of the attempt: verify the unpacked code again (L0) and remove
        it with the unpacked data parts. `(package digest, changed paths)` for each
        bundle whose code changed while it ran; the next attempt unpacks fresh code.
        A code directory that cannot be read or removed (a component made a directory
        unreadable) is checked and removed as far as possible, and the other packages
        are still checked."""
        changed: list[tuple[str, list[str]]] = []
        for package_digest, (target, data, written) in sorted(self._unpacked.items()):
            try:
                make_writable(target)
                # At L2 the kernel holds the code read-only (S9 9.4.9).
                unguarded = package_digest in self._unguarded
                paths = changed_paths(target, written) if unguarded else []
            except OSError:
                paths = ["."]  # the code directory as a whole cannot be read
            if paths:
                changed.append((package_digest, paths))
            for directory in (target, data):
                with contextlib.suppress(OSError):
                    remove_tree(directory)
        self._unpacked.clear()
        return changed

    def _launch_spec(
        self,
        launch: Launch,
        settings: LockedLaunch,
        manifest: Manifest,
        bundle: Path,
        data: Path,
        granted: Mapping[str, str],
    ) -> LaunchSpec:
        package_digest = launch.component[0]
        limits = launch.limits
        plan = self._plan(launch)
        if plan.profile is not None:
            variables = plan.variables
            files = plan.placeholder_files
        else:
            use = (
                next(g for g in self.lock.dynamic_instances if g.id == launch.group)
                if launch.group is not None
                else self.lock.instances[launch.instance]
            )
            variables, files = placeholders(
                manifest, granted, self.lock.credential_identities
            )
            variables.update(
                binding_variables(manifest, use.network_bindings, plan.data_mounts)
            )
        if plan.backend is None:
            self._unguarded.add(package_digest)
        return LaunchSpec(
            launcher=settings.launcher,
            package_digest=package_digest,
            bundle_path=bundle,
            data=tuple(
                (entry.mount, data / entry.name)
                for entry in manifest.data
                if not entry.bound
                and (
                    plan.backend is None or (entry.mode != "ro" and not entry.absolute)
                )
            ),
            host=settings.host,
            cpu=settings.cpu,
            gpu=settings.gpu,
            memory_mib=settings.memory_mib,
            environment={**settings.environment, **variables},
            data_defaults=tuple(
                (entry.name, data / entry.name)
                for entry in manifest.data
                if entry.bound and entry.optional and entry.name not in plan.data_mounts
            )
            if plan.backend is None
            else (),
            placement=settings.placement,
            launch_limit=limits.get("launch"),
            queue_limit=limits.get("queue"),
            sandbox=_sandbox(plan, manifest, data),
            listeners=launch.listeners,
            listener_excluded_ports=launch.listener_excluded_ports,
            trust=launch.trust,
            trees=tuple(sorted(launch.directories.items())),
            objects=self.objects,
            placeholder_files=files,
        )

    def _plan(self, launch: Launch) -> InstancePlan:
        """What `launch` gets on this machine."""
        if self.containment is None:
            return InstancePlan("debug")
        return self.containment.instances[launch.group or launch.instance]

    def containment_record(self) -> Containment:
        """The containment of this attempt (S9 9.16.2)."""
        if self.containment is None:
            return Containment()
        return Containment(self.containment.document, self.containment.tags)

    async def launch(self, launch: Launch) -> ProcessHost:
        """Start the host, complete the handshake, send `credentials` (S5 5.2, 5.6, 5.9)."""
        if self.objects is None:
            raise RuntimeError("attach the run's object store first")
        # A log belongs to the host that ended last; a new launch forgets an
        # unclaimed one, so that a failure of this launch is not given it.
        self._fresh.pop(launch.instance, None)
        self._outputs.pop(launch.instance, None)
        settings, granted = self._settings(launch)
        try:
            manifest = self.resolver.manifest(launch.component[1])
        except KeyError:
            raise HostFailure(
                "launch_failure",
                f"no resolved manifest {launch.component[1]} for {launch.instance}",
                finder="launcher",
                retryable=False,
            ) from None
        declared = manifest.host.command
        if settings.host != declared:
            raise self._launch_failure(
                launch.instance,
                LaunchFailure(
                    Refusal(
                        "host_mismatch",
                        f"the host command of {launch.instance}",
                        f"the lock has {settings.host!r}, the manifest {declared!r}",
                        "plan the run again from the component that you mean",
                        RefusalClass.VALIDITY,
                    )
                ),
            )
        bootstrap = Bootstrap(
            PROTOCOL_MAJOR,
            0,
            PROTOCOL_MINOR,
            Connection("fd", fd=0),
            FRAME_LIMIT,
            launch.instance,
            manifest.entry,
            self.lock.timebase,
        )
        undeclared = sorted(
            set(launch.directories)
            - {*manifest.snapshot_directories, *manifest.output_directories}
        )
        if undeclared:
            raise self._launch_failure(
                launch.instance,
                LaunchFailure(
                    Refusal(
                        "directory_restore_refused",
                        f"the snapshot directories of {launch.instance}",
                        f"the checkpoint holds {undeclared[0]}, which the manifest"
                        " does not declare, so that restoring would lose it",
                        "derive with a component that declares it",
                        RefusalClass.VALIDITY,
                    )
                ),
            )
        try:
            bundle, data = await self._bundle(launch.component[0])
            handle = await self.launcher.launch(
                self._launch_spec(launch, settings, manifest, bundle, data, granted),
                bootstrap,
            )
        except LaunchFailure as failure:
            raise self._launch_failure(launch.instance, failure) from None
        needs = {
            name: self.credentials[identifier]
            for name, identifier in plaintext_grants(manifest, granted).items()
        }
        redactor = Redactor(needs.values())
        hooks = RunHooks(
            launch.instance,
            PortSchemas(manifest, self.resolver),
            self,
            {view.format: view.version for view in manifest.views},
        )
        expected = declarations_from_manifest(manifest, self.lock.timebase)
        progress = launch.limits.get("transfer_progress")
        self.spool.mkdir(parents=True, exist_ok=True)
        reader, writer = await open_socket_streams(handle.connection)
        connection = FrameworkConnection(
            reader,
            writer,
            FrameworkProfile(
                expected_instance=launch.instance,
                # The framework speaks only the minors that the locked manifest
                # declares: a host that serves more negotiates within the lock.
                versions=_locked_versions(manifest),
                # Of each host only what its own manifest needs and declares: the
                # lock's features are the run's, and a host that offers less than
                # its manifest (`wake_on`) fails at launch, not at the first call
                # that uses it.
                required_features=manifest.needed_features()
                | (manifest.protocol.features & FRAMEWORK_FEATURES),
                frame_limit=FRAME_LIMIT,
                check_declarations=lambda claimed: _difference(expected, claimed),
            ),
            StoreObjectBackend(self.objects, self.spool),
            hooks=hooks,
            redactor=redactor,
            progress_seconds=None if progress is None else float(progress),
        )
        host = ProcessHost(launch, manifest, handle, connection, redactor, hooks)
        host.secrets = tuple(value.encode("utf-8") for value in needs.values())
        try:
            await within_launch_limit(
                handle, connection.accept(), launch.limits.get("launch")
            )
            await connection.send_credentials(needs)
            host.credential_recipients = tuple(
                {"instance": launch.instance, "need": name, "credential_id": identifier}
                for name, identifier in sorted(
                    plaintext_grants(manifest, granted).items()
                )
            )
        except LaunchFailure as failure:
            await self._end(host)
            raise self._launch_failure(launch.instance, failure) from None
        except HandshakeRefused as refused:
            await self._end(host)
            self.failures[launch.instance] = wire.FailureBody(
                class_="launch_failure",
                code=refused.refusal.code,
                finder="framework",
                message=str(refused.refusal),
            )
            raise HostFailure(
                "launch_failure",
                f"the handshake was refused: {refused.refusal}",
                finder="framework",
                retryable=False,
                validity=refused.refusal.refusal_class is RefusalClass.VALIDITY,
            ) from None
        except ConnectionFailed as error:
            await self._end(host)
            raise self._failure(launch.instance, error.failure) from None
        except BaseException:
            await self._end(host)
            raise
        return host

    # Calls -------------------------------------------------------------------------

    def _launch_failure(self, instance: str, failure: LaunchFailure) -> HostFailure:
        refusal = failure.refusal
        if failure.stderr:
            redacted = Redactor(self.credentials.values()).text(failure.stderr)
            self._fresh[instance] = Collected(None, "", redacted)
        self.failures[instance] = wire.FailureBody(
            class_="launch_failure",
            code=refusal.code,
            finder="launcher",
            message=str(refusal),
        )
        return HostFailure(
            "launch_failure",
            str(refusal),
            finder="launcher",
            code=refusal.code,
            retryable=failure.retryable,
            validity=failure.validity,
        )

    def _failure(self, instance: str, failure: wire.FailureBody) -> HostFailure:
        self.failures[instance] = failure
        return HostFailure(
            failure.class_,
            failure.message,
            finder=failure.finder,
            code=failure.code,
            detail=failure.detail,
            diagnosis=failure.component_diagnosis,
        )

    async def _watched(
        self, host: ProcessHost, kind: str, work: Awaitable[CallResult]
    ) -> CallResult:
        """Run one call under its watchdog (S4 4.15, S5 5.8 item 4)."""
        limit = host.launch.limits.get(kind)
        task = asyncio.ensure_future(work)
        try:
            while limit is not None:
                elapsed = host.connection.call_elapsed_ns()
                remaining = limit if elapsed is None else limit - elapsed / 1e9
                if elapsed is not None and remaining <= 0:
                    await host.connection.abort(
                        wire.FailureBody(
                            call=wire.CallReference(
                                execution=None, kind=_call_kind(kind)
                            ),
                            class_="watchdog_timeout",
                            finder="framework",
                            message=f"{kind} exceeded its limit of {limit:g} s",
                        )
                    )
                    break
                wait = WATCH_STEP if elapsed is None else max(remaining, 0.001)
                done, _ = await asyncio.wait({task}, timeout=wait)
                if done:
                    break
            result = await task
        except ConnectionFailed as error:
            raise self._failure(host.launch.instance, error.failure) from None
        except asyncio.CancelledError:
            task.cancel()
            raise
        if isinstance(result.answer, wire.MessageFailure):
            raise self._failure(host.launch.instance, result.answer.body)
        return result

    def _environment(self, host: ProcessHost) -> wire.Environment:
        return wire.Environment(scratch=host.handle.component_scratch)

    async def initialize(self, host: ProcessHost, t0: int) -> list[TimerSet]:
        result = await self._watched(
            host,
            "initialize",
            host.connection.initialize(
                wire.InitializeBody(
                    config=host.launch.config,
                    environment=self._environment(host),
                    t0=t0,
                    timebase=self.lock.timebase,
                )
            ),
        )
        assert isinstance(result.answer, wire.MessageInitialized)
        return [TimerSet(t.id, t.at) for t in result.answer.body.timers]

    async def restore(
        self, host: ProcessHost, snapshot: Entries, t: int
    ) -> Restored | RestoreRefused:
        sent = wire_snapshot(snapshot)
        try:
            result = await self._watched(
                host,
                "restore",
                host.connection.restore(
                    wire.RestoreBody(
                        config=host.launch.config,
                        environment=self._environment(host),
                        snapshot=sent,
                        t=t,
                        timebase=self.lock.timebase,
                    )
                ),
            )
        except HostFailure:
            exchange = host.connection.exchange
            if exchange is None or not exchange.unserved:
                raise
            # The host failed because the framework could not serve an object of
            # the snapshot (S5 5.10.2 item 5): not the component's failure.
            self.failures.pop(host.launch.instance, None)
            missing = sorted(exchange.unserved)
            exchange.unserved.clear()
            return RestoreRefused(
                f"the store could not produce {len(missing)} object(s) of the "
                f"snapshot, first {missing[0]}",
                framework=True,
            )
        if isinstance(result.answer, wire.MessageRefused):
            # A refusal reason is persisted in the hold: redact it like a failure.
            return RestoreRefused(host.redactor.text(result.answer.body.reason))
        host.baseline = converted(sent.entries, snapshot)
        return Restored()

    def elapsed(self, host: ProcessHost) -> int | None:
        if host.hooks.tag is not None:
            return None
        elapsed = host.connection.measured_elapsed_ns()
        return (
            None if elapsed is None else elapsed * self.lock.timebase // 1_000_000_000
        )

    def measuring(self, host: ProcessHost) -> MeasuredClock | None:
        if host.hooks.tag is not None:
            return None
        start = host.connection.measuring_since_ns()
        return None if start is None else MeasuredClock(start, self.lock.timebase)

    async def call(
        self, host: ProcessHost, request: CallRequest, *, tag: str | None
    ) -> Answer:
        host.hooks.tag = tag
        host.hooks.advance_written = (
            self.on_measured_write if request.measured and tag is None else None
        )
        result = await self._watched(
            host, "advance", host.connection.advance(advance_body(request))
        )
        assert isinstance(result.answer, wire.MessageAdvanced)
        duration = None
        round_trip = None
        if request.measured:
            round_trip = host.connection.round_trip_ns
            # The measured duration in ticks, rounded up (S4 4.8 item 2): from the
            # request fully written to the result fully received, with nothing
            # subtracted (the watchdog's exclusion of the framework's own latency
            # does not apply to d).
            elapsed = result.result_received_ns - result.dispatch_written_ns
            duration = -(-elapsed * self.lock.timebase // 1_000_000_000)
        return Answer(
            sched_result(result.answer.body),
            duration,
            evidence=result.evidence_received,
            round_trip=round_trip,
            task_steps=result.answer.body.task_steps,
        )

    async def capture(self, host: ProcessHost) -> Captured:
        result = await self._watched(host, "capture", host.connection.capture())
        assert result.snapshot is not None
        try:
            entries = run_entries(result.snapshot, host.baseline)
        except ProtocolViolation as violation:
            raise HostFailure(
                "protocol_violation", violation.message, finder="framework"
            ) from None
        directories = await self._capture_directories(host)
        host.captured = result
        host.pending = converted(result.snapshot, entries)
        assert isinstance(result.answer, wire.MessageCaptured)
        return Captured(
            dict(entries), directories, tuple(result.answer.body.open_tasks or ())
        )

    async def _capture_directories(
        self, host: ProcessHost
    ) -> dict[str, CitedObjectReference]:
        """Walk each snapshot directory from outside, at the boundary that the host's
        answer made (S7 7.11.1). It runs beside the event loop: another instance may
        be in a call, and a tree can be large."""
        assert self.objects is not None
        objects = cast(Publisher, self.objects)
        sandboxed = self._plan(host.launch).backend is not None

        budget = Budget(self.lock.snapshot_directory_bytes)

        def walk() -> dict[str, CitedObjectReference]:
            return {
                declared: capture_tree(
                    host.handle.place(declared),
                    objects,
                    sandboxed=sandboxed,
                    credentials=host.secrets,
                    budget=budget,
                )
                for declared in (
                    *host.manifest.snapshot_directories,
                    *host.manifest.output_directories,
                )
            }

        try:
            return await asyncio.to_thread(walk)
        except DirectoryRefused as refused:
            raise HostFailure(
                "component_error",
                host.redactor.text(str(refused)),
                finder="framework",
                code=refused.code,
            ) from None
        except OSError as error:
            raise HostFailure(
                "component_error",
                f"a snapshot directory could not be stored: {error}",
                finder="framework",
                code="capture_failed",
            ) from None

    async def captured_ok(self, host: ProcessHost) -> None:
        captured, host.captured = host.captured, None
        if captured is None:
            return
        try:
            await host.connection.confirm_capture(captured)
        except ConnectionFailed as error:
            raise self._failure(host.launch.instance, error.failure) from None
        host.baseline, host.pending = host.pending, {}

    # Ending ------------------------------------------------------------------------

    async def _end(self, host: ProcessHost) -> None:
        """Close the socket, end the process group, keep the logs (S5 5.13)."""
        if host.gone:
            return
        host.gone = True
        # A host that the framework ends has no exit status of its own.
        # It is read before the framework does anything to the host, so that a host
        # which exits because of the shutdown or the signal is not mistaken for one
        # that ended by itself (the stored status would depend on timing).
        if host.handle.status().state != "exited" and host.connection.failure:
            # The connection failed: the process is usually just exiting.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(host.handle.wait_exit(), EXIT_GRACE_SECONDS)
        ended_by_us = host.handle.status().state != "exited"
        await host.connection.shutdown()
        await host.handle.terminate()
        if host.manifest.output_directories:
            # After the process group is gone, before the working directory is.
            async with self._capturing:
                self._outputs[host.launch.instance] = await self._capture_outputs(host)
        logs = await host.handle.collect(host.redactor)
        if ended_by_us:
            logs = replace(logs, exit_status=None)
        self._fresh[host.launch.instance] = logs
        kept = self.logs.setdefault(host.launch.instance, [])
        kept.append(logs)
        del kept[:-LOGS_KEPT]

    async def _capture_outputs(self, host: ProcessHost) -> Outputs:
        """Walk each output directory from outside (3.4.1). A directory that cannot be
        read is recorded as refused and does not stop the others."""
        assert self.objects is not None
        objects = cast(Publisher, self.objects)
        sandboxed = self._plan(host.launch).backend is not None
        budget = Budget(self.lock.snapshot_directory_bytes)

        def walk() -> Outputs:
            trees: dict[str, CitedObjectReference] = {}
            refused: dict[str, tuple[str, str]] = {}
            for declared in host.manifest.output_directories:
                try:
                    trees[declared] = capture_tree(
                        host.handle.place(declared),
                        objects,
                        sandboxed=sandboxed,
                        credentials=host.secrets,
                        budget=budget,
                    )
                except DirectoryRefused as error:
                    refused[declared] = (error.code, host.redactor.text(str(error)))
                except OSError as error:
                    refused[declared] = (
                        "capture_failed",
                        host.redactor.text(f"could not be stored: {error}"),
                    )
            return Outputs(trees, refused)

        return await asyncio.to_thread(walk)

    def output_directories(self, instance: str) -> Outputs | None:
        return self._outputs.pop(instance, None)

    async def terminate(self, host: ProcessHost) -> None:
        """Terminate through the launcher (S5 5.13 item 3); never reused."""
        await self._end(host)

    def host_log(self, instance: str) -> HostLog | None:
        collected = self._fresh.pop(instance, None)
        if collected is None:
            return None
        every = collected.stderr.splitlines()
        # Apptainer's own notices come first and are not the host's error: the tail
        # keeps the host's lines, and notices only where there is room.
        notices = [line for line in every if _NOTICE.match(line)]
        own = [line for line in every if not _NOTICE.match(line)]
        lines = own[-LOG_TAIL_LINES:]
        room = LOG_TAIL_LINES - len(lines)
        lines = [*(notices[-room:] if room > 0 else []), *lines]
        return HostLog(
            collected.exit_status, tuple(line[:LOG_LINE_CHARS] for line in lines)
        )

    async def close(self, host: ProcessHost, reason: str) -> None:
        """`close`, then wait for the host to exit within the close limit."""
        limit = host.launch.limits.get("close")
        connection = host.connection
        try:
            if connection.failure is None:
                await self._watched(host, "close", connection.close(reason))
                await asyncio.wait_for(host.handle.wait_exit(), limit)
        except (CallSequenceError, TimeoutError, ConnectionError):
            pass
        finally:
            await self._end(host)

    def code_matches(self, instance: str, component: tuple[str, str]) -> bool:
        """The package_digest on disk has the locked digest and manifest (S7 7.2.2)."""
        package_digest, manifest = component
        path = self.resolver.directory_of(package_digest)
        if path is None:
            return False
        try:
            if digest_package(path) != package_digest:
                return False
        except (PackageError, OSError):
            return False
        try:
            self.resolver.manifest(manifest)
        except KeyError:
            return False
        return True


def plaintext_grants(manifest: Manifest, granted: Mapping[str, str]) -> dict[str, str]:
    """The grants whose values a host receives (`insecure_plaintext`, S5 5.9): every
    grant but those of network needs, whose values only the mediator holds."""
    network = {
        str(credential["name"])
        for name in manifest.network
        for credential in name.credentials
    }
    return {
        need: identifier for need, identifier in granted.items() if need not in network
    }


def _sandbox(
    plan: InstancePlan, manifest: Manifest, data: Path
) -> SandboxLaunch | None:
    """The sandbox of a launch: the plan, with package data at its place in this attempt."""
    if plan.backend is None:
        return None
    read_only, writable = package_data(manifest, plan.data_mounts)
    return SandboxLaunch(
        plan.backend,
        plan.root,
        plan.image,
        plan.image_environment,
        (
            *(ReadOnlyData(str(data / item.source), item.mount) for item in read_only),
            *plan.read_only,
        ),
        tuple((item, data / item.name.removeprefix("data-")) for item in writable),
        plan.profile,
    )


def _locked_versions(manifest: Manifest) -> dict[int, tuple[int, int]]:
    """The protocol versions the framework offers a host: its own, within the range
    of the locked manifest (S5 5.6 item 1)."""
    span = manifest.protocol.versions.get(PROTOCOL_MAJOR)
    if span is None:
        return {}
    return {PROTOCOL_MAJOR: (span[0], min(span[1], PROTOCOL_MINOR))}


def _package_failure(package: Path, digest: str, error: PackageError) -> LaunchFailure:
    """The launch failure of a package that cannot be unpacked as the lock says: a
    pool package with an unknown entry or a changed bundle was modified."""
    if error.code == "package_too_large":
        return LaunchFailure(
            Refusal(
                error.code,
                f"the package at {package}",
                error.why,
                package_fix(error),
                RefusalClass.ENGINEERING,
            ),
            retryable=False,
        )
    if is_pool_package(package):
        return LaunchFailure(
            Refusal(
                "package_modified",
                f"the pool package at {package}",
                f"it was modified: {error.why}",
                f"delete it and install it again: `{INSTALL_FIX}`",
                RefusalClass.VALIDITY,
            ),
            retryable=False,
        )
    if error.code == "digest_mismatch":
        return LaunchFailure(
            Refusal(
                "digest_mismatch",
                f"the package at {package}",
                f"{error.why}, the digest of the lock",
                "run the component that the lock names, or plan the run again",
                RefusalClass.VALIDITY,
            )
        )
    return LaunchFailure(
        Refusal(
            error.code,
            f"the package at {package}",
            error.why,
            "pack the component again and plan the run again",
            RefusalClass.VALIDITY,
        )
    )


def _call_kind(kind: str) -> wire.CallKind:
    if kind not in ("advance", "capture", "close", "initialize", "restore"):
        raise ValueError(kind)
    return kind  # type: ignore[return-value]


def _by_name(declarations: wire.Declarations) -> wire.Declarations:
    """The ports are a set keyed by name (S3 3.1): their order is not compared, and
    `model` is the spelling of `declared` in manifest 1, which a 1.x host may still use."""
    source = declarations.duration_source
    return dataclasses.replace(
        declarations,
        ports=tuple(sorted(declarations.ports, key=lambda p: p.name)),
        duration_source="declared" if source == "model" else source,
    )


def _difference(expected: wire.Declarations, claimed: wire.Declarations) -> str | None:
    if _by_name(expected) == _by_name(claimed):
        return None
    names = [
        field_name
        for field_name in expected.__dataclass_fields__
        if getattr(_by_name(expected), field_name)
        != getattr(_by_name(claimed), field_name)
    ]
    return "differs in " + ", ".join(names)
