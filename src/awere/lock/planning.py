"""Planning: resolving a run spec into a lock (spec S6 6.2) with every check of 6.6.

`plan` reads no files itself. It asks the `Resolver` for components and schemas, runs
every refusal check and notice, and builds the lock when nothing refuses. The result
carries the lock (or none), all refusals, all notices and the engineering settings
(S6 6.5), which are not part of the lock or its digest.
"""

from __future__ import annotations

import secrets as _secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import cast

import awere.lock.component_checks as component_checks
import awere.lock.network_checks as network_checks
import awere.lock.package_checks as package_checks
from awere.base.canonical import JsonValue
from awere.base.duration import (
    DurationError,
    TimebaseRefusal,
    plan_timebase,
    to_ticks,
)
from awere.base.lock.defaults import DEFAULT_WATCHDOG, default_pacing
from awere.base.lock.manifest import Manifest, manifest_digest, port_kinds
from awere.base.lock.netpackage import NetworkPackage, read_network_package
from awere.base.lock.reading import DeclarationError, join
from awere.base.lock.selectors import NameIndex, NoNames, component_selector
from awere.base.refusal import Notice, Refusal, RefusalClass, Refused
from awere.base.refusing import SchemaPackageRefusal
from awere.base.schema.compat import SchemaRef
from awere.base.schema.document import SchemaDocumentError, schema_from_value
from awere.base.schema.model import Schema
from awere.base.versions import find_version_error, version_fix
from awere.lock.check_context import Component, Context, DeclaredName
from awere.lock.lock import (
    Lock,
    LockedComponent,
    LockedConnection,
    LockedDuration,
    LockedDynamicGroup,
    LockedEnd,
    LockedInjection,
    LockedInstance,
    LockedLaunch,
    LockedOrder,
)
from awere.lock.resolver import (
    CURRENT_SUPPORT,
    FrameworkSupport,
    KnownBadList,
    NoKnownBad,
    ResolutionError,
    Resolver,
)
from awere.lock.runspec import (
    ClockSpec,
    ComponentRef,
    Connection,
    DurationSourceSpec,
    DynamicGroupSpec,
    Endpoint,
    EndSpec,
    EngineeringSettings,
    InjectionSpec,
    InstanceSpec,
    Launch,
    OptionsSpec,
    OrderSpec,
    OrderVariant,
    RunSpec,
)

SEED_LIMIT = 2**63


@dataclass(frozen=True, slots=True)
class ReferenceResolution:
    """An authored selector and its resolution, for command output."""

    pointer: str
    reference: JsonValue
    resolved: str
    digest: str

    def document(self) -> dict[str, JsonValue]:
        return {
            "pointer": self.pointer,
            "reference": self.reference,
            "resolved": self.resolved,
            "digest": self.digest,
        }


@dataclass(frozen=True, slots=True)
class PlanResult:
    """The outcome of planning: a lock and notices, or refusals (S6 6.2 item 4)."""

    lock: Lock | None
    refusals: tuple[Refusal, ...]
    notices: tuple[Notice, ...]
    engineering: EngineeringSettings
    """The engineering settings with defaults applied; outside the lock."""
    network: tuple[DeclaredName, ...] = ()
    """What each instance and group declares on the network, with its routes and
    grants (S9 9.6.2): what `awere run --plan` lists."""

    references: tuple[ReferenceResolution, ...] = ()

    @property
    def ok(self) -> bool:
        return self.lock is not None


def schema_key(ref: SchemaRef) -> str:
    """The key of a schema in the lock: `id@major.minor`."""
    return f"{ref.id}@{ref.version}"


def plan(
    spec: RunSpec,
    resolver: Resolver,
    *,
    known_bad: KnownBadList | None = None,
    support: FrameworkSupport = CURRENT_SUPPORT,
    seed_source: Callable[[], int] | None = None,
    internal_launchers: bool = False,
    read_index: Callable[[], NameIndex] = NoNames,
) -> PlanResult:
    """Resolve a run spec into a lock, running every check of S6 6.6.

    `seed_source` supplies the run-wide seed when the run spec sets none;
    the default draws a random seed that the lock then records. `internal_launchers`
    lets a run spec name the launcher `peer`, which only the conformance suite does.
    """
    refusals: list[Refusal] = []
    notices: list[Notice] = []
    try:
        spec, references = _resolve_names(spec, read_index, notices)
    except Refused as error:
        return PlanResult(None, tuple(error.refusals), tuple(notices), spec.engineering)
    components = _resolve_components(spec, resolver, refusals)
    schemas = _resolve_schemas(components, resolver, refusals)
    ctx = Context(
        spec,
        components,
        schemas,
        support,
        known_bad or NoKnownBad(),
        internal_launchers,
        _resolve_packages(spec, resolver, refusals),
    )

    found, structure = component_checks.links(ctx)
    refusals += structure
    refusals += component_checks.schema_compatibility(found, schemas)
    refusals += component_checks.real_components_in_logical_run(ctx)
    refusals += component_checks.hold_in_real_time_run(ctx)
    refusals += component_checks.times_after_the_end(ctx)
    refusals += component_checks.retry_above_manifest(ctx)
    refusals += component_checks.eager_policy_supported(ctx)
    refusals += component_checks.duration_source_mismatch(ctx)
    refusals += component_checks.evaluator_rules(ctx)
    refusals += component_checks.request_rules(found, ctx)
    refusals += component_checks.order_names(ctx)
    protocol, version, features = component_checks.protocol_support(ctx)
    refusals += protocol
    refusals += network_checks.credential_grants(ctx)
    refusals += component_checks.isolation_levels(ctx)
    refusals += network_checks.route_time_unprovable(ctx)
    refusals += network_checks.network_names(ctx)
    refusals += network_checks.route_rules(ctx)
    mediator_refusals, mediator_notices = network_checks.mediator_confinement(ctx)
    refusals += mediator_refusals
    notices += mediator_notices
    refusals += network_checks.route_durations(ctx)
    refusals += package_checks.package_rules(ctx)
    refusals += component_checks.launcher_rules(ctx)
    refusals += component_checks.data_bindings(ctx)
    refusals += component_checks.isolation_rules(ctx)
    refusals += component_checks.dynamic_instance_rules(ctx)
    bad_refusals, bad_notices = component_checks.known_bad_list(ctx)
    refusals += bad_refusals
    configs, config_refusals = component_checks.validated_configs(ctx)
    refusals += config_refusals
    injections, injection_refusals = component_checks.validated_injections(ctx)
    refusals += injection_refusals

    notices += component_checks.graph_notices(ctx, found)
    notices += component_checks.model_duration_in_real_time(ctx)
    notices += bad_notices
    notices += component_checks.unconnected_ports(ctx)
    notices += component_checks.may_not_terminate(ctx)
    notices += component_checks.snapshot_unavailable(ctx)

    lock = None
    unresolved = len(components) < len(
        {i.component for i in spec.instances.values()}
        | {p.component for p in spec.dynamic_instances}
    )
    if not refusals and not unresolved and version is not None:
        built = _build_lock(
            ctx, configs, injections, version, features, seed_source or _random_seed
        )
        if isinstance(built, Refusal):
            refusals.append(built)
        else:
            lock = built
    return PlanResult(
        lock,
        tuple(refusals),
        tuple(notices),
        spec.engineering,
        network_checks.network_listing(ctx),
        references,
    )


def _resolve_names(
    spec: RunSpec, read_index: Callable[[], NameIndex], notices: list[Notice]
) -> tuple[RunSpec, tuple[ReferenceResolution, ...]]:
    """Resolve every authored selector from one index snapshot."""
    current: NameIndex | None = None
    references: list[ReferenceResolution] = []

    def index() -> NameIndex:
        nonlocal current
        if current is None:
            current = read_index()
        return current

    def resolve_data(source: Mapping[str, JsonValue], pointer: str) -> str:
        name = cast(str, source["name"])
        digest = index().resolve_data(name, f"resolving data at {pointer}")
        references.append(ReferenceResolution(pointer, {"name": name}, name, digest))
        return digest

    def bindings(
        sources: Mapping[str, Mapping[str, JsonValue]], pointer: str
    ) -> dict[str, Mapping[str, JsonValue]]:
        return {
            key: {"digest": resolve_data(source, join(pointer, key))}
            if "name" in source
            else source
            for key, source in sorted(sources.items())
        }

    components = dict(spec.components)
    for key, ref in sorted(spec.components.items()):
        named = ref.named
        if named is None:
            continue
        pointer = join("/components", key)
        names = index()
        try:
            version, digest = names.resolve_component(
                named, f"resolving component at {pointer}"
            )
        except Refused as error:
            raise Refused(
                *(replace(item, pointer=pointer) for item in error.refusals)
            ) from error
        display = component_selector(named.name, version)
        components[key] = ComponentRef(digest=digest)
        references.append(
            ReferenceResolution(pointer, ref.document(key), display, digest)
        )
        if named.version is None:
            notices.append(
                Notice("component_version_implied", f"{key} resolves to {display}")
            )

    instances = {
        name: replace(
            instance,
            data_bindings=bindings(
                instance.data_bindings, join(join("/instances", name), "data_bindings")
            ),
        )
        for name, instance in spec.instances.items()
    }
    groups = tuple(
        replace(
            group,
            data_bindings=bindings(
                group.data_bindings,
                join(join("/dynamic_instances", number), "data_bindings"),
            ),
        )
        for number, group in enumerate(spec.dynamic_instances)
    )
    if not references:
        return spec, ()
    return replace(
        spec,
        components=components,
        instances=instances,
        dynamic_instances=groups,
    ), tuple(references)


def _resolve_packages(
    spec: RunSpec, resolver: Resolver, refusals: list[Refusal]
) -> dict[str, NetworkPackage]:
    """The manifest of each selected network package, from the component pool by
    digest (S9 9.6.9): a resolver without packages finds none."""
    selections = spec.network.get("packages", {})
    assert isinstance(selections, Mapping)
    resolve = getattr(resolver, "network_package", None)
    found: dict[str, NetworkPackage] = {}
    for key, selection in sorted(selections.items()):
        digest = str(cast(Mapping[str, object], selection)["package"])
        stopped = f"network package {key}"
        try:
            if resolve is None:
                raise ResolutionError(
                    f"{digest}: this planning has no component pool",
                    code="component_not_found",
                    fix="plan in an experiment directory whose pool holds it",
                )
            found[key] = read_network_package(resolve(digest))
        except ResolutionError as error:
            refusals.append(
                Refusal(
                    error.code or "component_not_found",
                    stopped,
                    str(error),
                    error.fix or "install the package with `awere install`",
                    RefusalClass.ENGINEERING,
                )
            )
        except DeclarationError as error:
            refusals.append(
                Refusal(
                    "manifest_invalid",
                    stopped,
                    f"{digest} is no valid awere.network-package: {error}",
                    "correct the package's manifest.json and install it again",
                    RefusalClass.VALIDITY,
                )
            )
    return found


def _random_seed() -> int:
    return _secrets.randbelow(SEED_LIMIT)


def _resolve_components(
    spec: RunSpec, resolver: Resolver, refusals: list[Refusal]
) -> dict[str, Component]:
    used = sorted(
        {i.component for i in spec.instances.values()}
        | {p.component for p in spec.dynamic_instances}
    )
    result: dict[str, Component] = {}
    for key in used:
        ref: ComponentRef = spec.components[key]
        pointer = join("/components", key)
        try:
            resolved = resolver.component(ref)
        except ResolutionError as error:
            modified = error.code == "package_modified"
            refusals.append(
                Refusal(
                    error.code or "component_not_found",
                    f"component {key} ({ref})",
                    str(error),
                    error.fix
                    or "install or publish the component, or correct its path or digest",
                    RefusalClass.VALIDITY if modified else RefusalClass.ENGINEERING,
                    pointer,
                )
            )
            continue
        try:
            manifest = Manifest.from_document(resolved.manifest)
        except DeclarationError as error:
            refusals.append(
                Refusal(
                    "version_unsupported"
                    if find_version_error(error)
                    else "manifest_invalid",
                    f"manifest of component {key} ({ref})",
                    error.reason if find_version_error(error) else str(error),
                    version_fix("awere.manifest")
                    if find_version_error(error)
                    else "correct the manifest so that it conforms to awere.manifest",
                    RefusalClass.VALIDITY,
                    pointer,
                )
            )
            continue
        result[key] = Component(
            ref, resolved.package_digest, manifest, manifest_digest(resolved.manifest)
        )
    return result


def _resolve_schemas(
    components: dict[str, Component], resolver: Resolver, refusals: list[Refusal]
) -> dict[SchemaRef, Schema]:
    wanted: set[SchemaRef] = set()
    for component in components.values():
        wanted.add(component.manifest.config_schema)
        wanted.update(port.schema for port in component.manifest.ports)
    result: dict[SchemaRef, Schema] = {}
    for ref in sorted(wanted, key=schema_key):
        try:
            document = resolver.schema(ref)
        except ResolutionError as error:
            details = (
                error.code or "schema_unresolved",
                f"schema {ref}",
                str(error),
                error.fix
                or "import the schema package that provides it, or correct the"
                " schema id and version",
                RefusalClass.VALIDITY
                if error.code == "schema_conflict"
                else RefusalClass.ENGINEERING,
            )
            if error.schema_package is None:
                refusals.append(Refusal(*details))
            else:
                refusals.append(
                    SchemaPackageRefusal(
                        *details, package_directory=error.schema_package
                    )
                )
            continue
        try:
            schema = schema_from_value(document)
        except SchemaDocumentError as error:
            refusals.append(
                Refusal(
                    "version_unsupported"
                    if find_version_error(error)
                    else "schema_invalid",
                    f"schema {ref}",
                    error.reason
                    if find_version_error(error)
                    else f"the schema document breaks the format at {error.pointer or '/'}: {error.reason}",
                    version_fix("awere.schema")
                    if find_version_error(error)
                    else error.fix or "correct the schema document at that pointer",
                    RefusalClass.ENGINEERING,
                    error.pointer or "/",
                )
            )
            continue
        if schema.id != ref.id or schema.version != ref.version:
            refusals.append(
                Refusal(
                    "schema_unresolved",
                    f"schema {ref}",
                    f"the resolved document is {schema.id} {schema.version}",
                    "resolve the schema by the id and version the manifest declares",
                    RefusalClass.ENGINEERING,
                )
            )
            continue
        if schema.root is None:
            refusals.append(
                Refusal(
                    "schema_no_root",
                    f"schema {ref}",
                    "a schema that a port or a configuration uses has no `root`, so "
                    "there is no type that its values conform to and nothing to check "
                    "them against (S5 5.14)",
                    "add `root`, the name of the type that a top-level value has, to "
                    "the schema document",
                    RefusalClass.ENGINEERING,
                )
            )
            continue
        result[ref] = schema
    return result


def _timebase_refusal(refusal: TimebaseRefusal) -> Refusal:
    return Refusal(
        "timebase_range",
        refusal.stopped,
        refusal.why,
        refusal.fix,
        RefusalClass.ENGINEERING,
    )


def _build_lock(
    ctx: Context,
    configs: dict[str, JsonValue],
    injection_values: list[JsonValue],
    version: str,
    features: tuple[str, ...],
    seed_source: Callable[[], int],
) -> Lock | Refusal:
    spec, options = ctx.spec, ctx.spec.options
    uses = ctx.uses()
    lookaheads = [component.manifest.lookahead for _, component, _ in uses]
    periods = [
        i.sampled_period
        for i in spec.instances.values()
        if i.sampled_period is not None
    ]
    pacing: Fraction | None = None
    if options.clock.kind == "real_time":
        pacing = options.clock.pacing or default_pacing(lookaheads + periods)
    declared: list[Fraction] = [*lookaheads, *periods, *options.checkpoints]
    declared += [injection.at for injection in options.injections]
    if pacing is not None:
        declared.append(pacing)
    end = options.end.logical_end
    timebase = plan_timebase(declared, end=end, explicit=options.timebase)
    if isinstance(timebase, TimebaseRefusal):
        return _timebase_refusal(timebase)

    try:

        def locked(value: Fraction) -> LockedDuration:
            return LockedDuration(value, to_ticks(value, timebase).ticks)

        instances = {
            name: _locked_instance(ctx, name, configs[name], locked)
            for name in sorted(spec.instances)
        }
        group_lookaheads = {
            group.id: locked(ctx.components[group.component].manifest.lookahead)
            for group in spec.dynamic_instances
        }
        locked_pacing = None if pacing is None else locked(pacing)
        locked_end = LockedEnd(
            logical_end=None if end is None else locked(end),
            max_messages_total=options.end.max_messages_total,
            max_messages_per_instance=options.end.max_messages_per_instance,
            max_microsteps_per_instant=options.end.max_microsteps_per_instant,
        )
        checkpoints = tuple(locked(value) for value in options.checkpoints)
        injections = tuple(
            sorted(
                (
                    LockedInjection(locked(item.at), item.instance, item.port, value)
                    for item, value in zip(
                        options.injections, injection_values, strict=True
                    )
                ),
                key=lambda item: (item.at.ticks, item.instance, item.port),
            )
        )
    except DurationError as error:
        return Refusal(
            "timebase_overflow",
            f"a logical duration at timebase {timebase}",
            str(error),
            "shorten the duration or lower the timebase",
            RefusalClass.ENGINEERING,
        )

    order = options.same_instant_order
    seed = seed_source() if options.seed is None else options.seed
    locked_order = LockedOrder(
        seed=seed,
        default=order.default if order else OrderVariant("seeded_shuffle"),
        receivers=dict(order.receivers) if order else {},
    )
    has_real = ctx.has_real_component()
    preset = options.failure_preset or (
        "unattended" if ctx.real_time and has_real else "hold"
    )
    schemas = {
        schema_key(ref): schema.digest
        for ref, schema in sorted(ctx.schemas.items(), key=lambda kv: schema_key(kv[0]))
    }
    connections = tuple(
        sorted(
            (LockedConnection(str(c.source), str(c.target)) for c in spec.connections),
            key=lambda c: (c.source, c.target),
        )
    )
    dynamic_instances = tuple(
        LockedDynamicGroup(
            id=group.id,
            component=_locked_component(ctx.components[group.component]),
            connections=tuple(
                sorted(
                    (
                        LockedConnection(str(c.source), str(c.target))
                        for c in group.connections
                    ),
                    key=lambda c: (c.source, c.target),
                )
            ),
            max_instances=group.max_instances,
            managers=group.managers,
            launch=_locked_launch(group.launch, ctx.components[group.component]),
            credentials=group.credentials,
            allow_insecure_credentials=group.allow_insecure_credentials,
            watchdog={**DEFAULT_WATCHDOG, **spec.options.watchdog},
            isolation=group.isolation or options.isolation,
            network=tuple(sorted(group.network)),
            network_bindings=dict(group.network_bindings),
            data_bindings=dict(group.data_bindings),
            lookahead=group_lookaheads[group.id],
            duration_source=ctx.components[group.component].manifest.duration_kind,
            port_kinds=port_kinds(ctx.components[group.component].manifest),
            deterministic=ctx.components[group.component].manifest.deterministic,
            retry=_group_retry(ctx.components[group.component].manifest),
        )
        for group in sorted(spec.dynamic_instances, key=lambda p: p.id)
    )
    return Lock(
        clock=options.clock.kind,
        pacing=locked_pacing,
        timebase=timebase,
        end=locked_end,
        checkpoints=checkpoints,
        injections=injections,
        same_instant_order=locked_order,
        failure_preset=preset,
        recording_messages=options.recording_messages,
        durability=options.durability,
        snapshot_directory_bytes=options.snapshot_directory_bytes,
        instances=instances,
        connections=connections,
        schemas=schemas,
        dynamic_instances=dynamic_instances,
        protocol_version=version,
        protocol_features=features,
        credential_identities=spec.credential_identities,
        metadata=spec.metadata,
        annotations=spec.annotations,
        network=spec.network,
    )


def lock_spec(lock: Lock) -> RunSpec:
    """The run spec that plans exactly into `lock` (with the same resolver).

    Every component is keyed internally by its package digest. The spec uses
    explicit defaults and the lock's timebase and seed. A restore or derive
    changes this spec and plans it again, so that
    its lock passes every check of S6 6.6 (S10 10.8).
    """

    def launch(locked: LockedLaunch) -> Launch:
        return Launch(
            launcher=locked.launcher,
            cpu=locked.cpu,
            gpu=locked.gpu,
            memory_mib=locked.memory_mib,
            environment=dict(locked.environment),
            placement=locked.placement,
        )

    def connection(locked: LockedConnection) -> Connection:
        source, _, out = locked.source.partition(".")
        target, _, into = locked.target.partition(".")
        return Connection(Endpoint(source, out), Endpoint(target, into))

    components = {
        component.package_digest: ComponentRef(digest=component.package_digest)
        for component in [i.component for i in lock.instances.values()]
        + [p.component for p in lock.dynamic_instances]
    }
    instances = {
        name: InstanceSpec(
            component=instance.component.package_digest,
            config=instance.config,
            launch=launch(instance.launch),
            sampled_period=None
            if instance.sampled_period is None
            else instance.sampled_period.seconds,
            run_ending=instance.run_ending,
            retry=instance.retry,
            watchdog=dict(instance.watchdog),
            credentials=instance.credentials,
            allow_insecure_credentials=instance.allow_insecure_credentials,
            duration_source=DurationSourceSpec(
                instance.duration_source, instance.concurrency_limit
            ),
            isolation=instance.isolation,
            network=instance.network,
            network_bindings=dict(instance.network_bindings),
            data_bindings=dict(instance.data_bindings),
        )
        for name, instance in lock.instances.items()
    }
    dynamic_instances = tuple(
        DynamicGroupSpec(
            id=group.id,
            component=group.component.package_digest,
            connections=tuple(connection(c) for c in group.connections),
            max_instances=group.max_instances,
            managers=group.managers,
            launch=launch(group.launch),
            credentials=group.credentials,
            allow_insecure_credentials=group.allow_insecure_credentials,
            isolation=group.isolation,
            network=group.network,
            network_bindings=dict(group.network_bindings),
            data_bindings=dict(group.data_bindings),
        )
        for group in lock.dynamic_instances
    )
    end = lock.end
    order = lock.same_instant_order
    options = OptionsSpec(
        isolation="debug",  # Each instance and group below states its own.
        timebase=lock.timebase,
        clock=ClockSpec(
            lock.clock, None if lock.pacing is None else lock.pacing.seconds
        ),
        failure_preset=lock.failure_preset,
        end=EndSpec(
            logical_end=None if end.logical_end is None else end.logical_end.seconds,
            max_messages_total=end.max_messages_total,
            max_messages_per_instance=end.max_messages_per_instance,
            max_microsteps_per_instant=end.max_microsteps_per_instant,
        ),
        seed=order.seed,
        same_instant_order=OrderSpec(order.default, dict(order.receivers)),
        checkpoints=tuple(c.seconds for c in lock.checkpoints),
        injections=tuple(
            InjectionSpec(i.at.seconds, i.instance, i.port, i.value)
            for i in lock.injections
        ),
        # The dynamic instances' limits are the run-wide ones; every instance states its own.
        watchdog=dict(lock.dynamic_instances[0].watchdog)
        if lock.dynamic_instances
        else {},
        recording_messages=lock.recording_messages,
        durability=lock.durability,
        snapshot_directory_bytes=lock.snapshot_directory_bytes,
    )
    return RunSpec(
        components=components,
        instances=instances,
        connections=tuple(connection(c) for c in lock.connections),
        dynamic_instances=dynamic_instances,
        options=options,
        credential_identities=dict(lock.credential_identities),
        metadata=dict(lock.metadata),
        annotations=dict(lock.annotations),
        network=dict(lock.network),
    )


def _locked_component(component: Component) -> LockedComponent:
    return LockedComponent(component.package_digest, component.manifest_digest)


def _group_retry(manifest: Manifest) -> str:
    if not manifest.deterministic:
        return "none"
    return manifest.retry or "single_step"


def _locked_instance(
    ctx: Context,
    name: str,
    config: JsonValue,
    locked: Callable[[Fraction], LockedDuration],
) -> LockedInstance:
    instance = ctx.spec.instances[name]
    component = ctx.components[instance.component]
    manifest = component.manifest
    watchdog = {**DEFAULT_WATCHDOG, **ctx.spec.options.watchdog, **instance.watchdog}
    launch = instance.launch
    limit = (
        None
        if instance.duration_source is None
        else instance.duration_source.concurrency_limit
    )
    return LockedInstance(
        component=_locked_component(component),
        category=manifest.category,
        driving=manifest.driving,
        lookahead=locked(manifest.lookahead),
        config=config,
        run_ending=instance.run_ending,
        retry=component_checks.retry_of(component, instance),
        watchdog=watchdog,
        launch=_locked_launch(launch, component),
        credentials=instance.credentials,
        allow_insecure_credentials=instance.allow_insecure_credentials,
        isolation=instance.isolation or ctx.spec.options.isolation,
        network=tuple(sorted(instance.network)),
        network_bindings=dict(instance.network_bindings),
        data_bindings=dict(instance.data_bindings),
        duration_source=manifest.duration_kind,
        concurrency_limit=limit,
        sampled_period=None
        if instance.sampled_period is None
        else locked(instance.sampled_period),
        port_kinds=port_kinds(manifest),
        deterministic=manifest.deterministic,
    )


def _locked_launch(launch: Launch, component: Component) -> LockedLaunch:
    """The locked launch spec: the run spec's plus the package digest (S5 5.2.1)."""
    return LockedLaunch(
        launcher=launch.launcher,
        package_digest=component.package_digest,
        cpu=launch.cpu,
        gpu=launch.gpu,
        memory_mib=launch.memory_mib,
        environment=dict(launch.environment),
        placement=launch.placement,
        host=component.manifest.host.command,
    )
