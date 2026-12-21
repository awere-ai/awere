"""The planning checks and notices of spec S6 6.6 on components and their connections.

Connections and their schemas, request and reply pairs, timing (clock, retry, eager
advance, durations, times after the end), protocol versions and features, isolation
levels and floors, launchers, data bindings, dynamic instances, the known-bad list,
configs and injections; then the notices. Each check reads a `Context`
(`awere.lock.check_context`).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

import awere.lock.graph as graph
from awere.base.canonical import JsonValue
from awere.base.duration import DurationError, format_duration, to_ticks
from awere.base.lock.defaults import resolve_retry
from awere.base.lock.manifest import PortDecl
from awere.base.refusal import Notice, Refusal, RefusalClass
from awere.base.schema.compat import (
    Incompatibility,
    SchemaRef,
    incompatibility,
    minor_evolution_problem,
)
from awere.base.schema.model import Schema
from awere.base.schema.validate import ValidationError, find_objects, validate
from awere.base.versions import version_message
from awere.lock.check_context import Component, Context, Link
from awere.lock.runspec import (
    INSTANCE,
    ISOLATION_LEVELS,
    Connection,
    InstanceSpec,
    OrderVariant,
)

DYNAMIC_INSTANCE_SCHEMAS = ("awere.dynamic-instances",)
VALIDITY = RefusalClass.VALIDITY
ENGINEERING = RefusalClass.ENGINEERING


def links(ctx: Context) -> tuple[list[Link], list[Refusal]]:
    """Resolve every connection of the run and of the groups.

    A connection that does not join an output port to an input port of different
    instances, or that mixes request and reply roles with other roles, is refused
    (S3 3.3 item 1, 3.4).
    """
    found: list[Link] = []
    refusals: list[Refusal] = []
    batches: list[tuple[str, tuple[Connection, ...], Component | None]] = [
        ("run", ctx.spec.connections, None)
    ]
    for group in ctx.spec.dynamic_instances:
        batches.append(
            (
                f"group {group.id}",
                group.connections,
                ctx.components.get(group.component),
            )
        )
    for owner, connections, dynamic in batches:
        for connection in connections:
            sides = []
            for end in (connection.source, connection.target):
                component = (
                    dynamic
                    if end.instance == INSTANCE
                    else ctx.instance_component(end.instance)
                )
                sides.append(component)
            source_component, target_component = sides
            if source_component is None or target_component is None:
                continue
            link_text = f"connection {connection.source} -> {connection.target}"
            source = source_component.manifest.port(connection.source.port)
            target = target_component.manifest.port(connection.target.port)
            problem = _link_problem(connection, source, target)
            if problem is not None:
                refusals.append(
                    Refusal(
                        "connection_invalid",
                        f"{link_text} ({owner})",
                        problem[0],
                        problem[1],
                        VALIDITY,
                    )
                )
                continue
            assert source is not None and target is not None
            found.append(
                Link(
                    connection,
                    connection.source.instance,
                    connection.target.instance,
                    source,
                    target,
                    source_component,
                    target_component,
                    owner,
                )
            )
    return found, refusals


def _link_problem(
    connection: Connection, source: PortDecl | None, target: PortDecl | None
) -> tuple[str, str] | None:
    if connection.source.instance == connection.target.instance:
        return (
            "a connection links two different instances (S3 3.3)",
            "connect the port to another instance, or model the loop inside the component",
        )
    if source is None:
        return (
            f"the sender has no port {connection.source.port!r}",
            "name a port that the sender's manifest declares",
        )
    if target is None:
        return (
            f"the receiver has no port {connection.target.port!r}",
            "name a port that the receiver's manifest declares",
        )
    if source.direction != "out":
        return (
            f"port {connection.source} is an input port",
            "start the connection at an output port",
        )
    if target.direction != "in":
        return (
            f"port {connection.target} is an output port",
            "end the connection at an input port",
        )
    if "request" in (source.role, target.role) or "reply" in (source.role, target.role):
        if source.role != target.role:
            return (
                f"the port roles differ ({source.role} and {target.role}); request ports"
                " connect to request ports and reply ports to reply ports (S3 3.4)",
                "connect ports with the same request or reply role",
            )
    return None


# Refusals ------------------------------------------------------------------------


def schema_compatibility(
    found: list[Link], schemas: Mapping[SchemaRef, Schema]
) -> list[Refusal]:
    """A connection's schemas must be compatible (S3 3.5).

    When the receiver's minor version is newer than the sender's, the two documents
    are compared under the evolution check in spec/schema/README.md."""
    result = []
    for link in found:
        sender, receiver = link.source.schema, link.target.schema
        problem = incompatibility(sender, receiver)
        if problem is None:
            problem = _not_a_minor(sender, receiver, schemas)
        if problem is not None:
            result.append(
                Refusal(
                    "schema_incompatible",
                    f"{link.text()} ({link.owner}): {problem.stopped}",
                    problem.why,
                    problem.fix,
                    VALIDITY,
                )
            )
    return result


def _not_a_minor(
    sender: SchemaRef, receiver: SchemaRef, schemas: Mapping[SchemaRef, Schema]
) -> Incompatibility | None:
    """Why the receiver's document is not a valid later minor of the sender's, if so."""
    if sender.version.minor >= receiver.version.minor:
        return None
    older, newer = schemas.get(sender), schemas.get(receiver)
    if older is None or newer is None:
        return None
    reason = minor_evolution_problem(older, newer)
    if reason is None:
        return None
    return Incompatibility(
        f"connection from {sender} to {receiver}",
        f"{receiver} is not a valid minor of {sender}: {reason}. A minor version"
        " only adds optional fields, enum values and union variants",
        f"change {receiver} to add only that, or use a new major version of"
        f" {receiver.id}",
    )


def real_components_in_logical_run(ctx: Context) -> list[Refusal]:
    """A real component may not appear live in a logical run (S4 4.3)."""
    if ctx.real_time:
        return []
    return [
        Refusal(
            "real_component_in_logical_run",
            f"{name} with a real component in a logical run",
            "a real component has its own clock, so a logical run cannot be"
            " deterministic with it (S4 4.3)",
            "use an advance-driven component in a logical run (S4 4.3)",
            VALIDITY,
        )
        for name, component, _ in ctx.uses()
        if component.manifest.driving == "real"
    ]


def hold_in_real_time_run(ctx: Context) -> list[Refusal]:
    """Refuse `hold` with a real component (S6 6.6; see S10 in notes/DEFERRED.md)."""
    if (
        ctx.real_time
        and ctx.has_real_component()
        and ctx.spec.options.failure_preset == "hold"
    ):
        return [
            Refusal(
                "hold_with_real_component",
                "failure_preset hold in a real_time run with a real component",
                "reality does not stop, so the run cannot hold at a failure (S6 6.6)",
                "use failure_preset unattended (the default here) or strict",
                ENGINEERING,
            )
        ]
    return []


def retry_of(component: Component, instance: InstanceSpec) -> str:
    """The retry that applies to an instance (S6 6.3.2)."""
    manifest = component.manifest
    return resolve_retry(
        deterministic=manifest.deterministic,
        declared=manifest.retry,
        requested=instance.retry,
    )


def retry_above_manifest(ctx: Context) -> list[Refusal]:
    """A run spec may lower an instance's retry, never raise it (S6 6.3.2)."""
    result = []
    for name, component, instance in ctx.uses():
        manifest = component.manifest
        if instance is None or instance.retry is None:
            continue
        allowed = resolve_retry(
            deterministic=manifest.deterministic,
            declared=manifest.retry,
            requested=None,
        )
        if allowed == "none" and instance.retry != "none":
            result.append(
                Refusal(
                    "retry_above_manifest",
                    f"instance {name} with retry {instance.retry}",
                    "the manifest allows no retry (retry none, or a component that is "
                    "not deterministic), and a run spec may lower the retry but not "
                    "raise it",
                    "remove retry from the instance, or declare retry in the manifest",
                    VALIDITY,
                )
            )
    return result


def eager_policy_supported(ctx: Context) -> list[Refusal]:
    """The run spec's eager-advance policy is one the controller implements.

    The run spec reader accepts `adaptive` (S4 4.13), but the reference implementation
    implements `never` and `threshold` only.
    """
    policy = ctx.spec.engineering.eager_advance.policy
    if policy != "adaptive":
        return []
    return [
        Refusal(
            "eager_advance_adaptive",
            "engineering.eager_advance with the policy 'adaptive'",
            "this version implements the eager-advance policies 'never' and "
            "'threshold' only (S4 4.13)",
            "set engineering.eager_advance.policy to 'threshold' with a delta_min, "
            "or to 'never'",
            ENGINEERING,
        )
    ]


def duration_source_mismatch(ctx: Context) -> list[Refusal]:
    """The run spec may add a concurrency limit but not change the source (S6 6.3.2)."""
    result = []
    for name, component, instance in ctx.uses():
        wanted = None if instance is None else instance.duration_source
        if wanted is not None and wanted.kind != component.manifest.duration_kind:
            result.append(
                Refusal(
                    "duration_source_mismatch",
                    f"instance {name} with duration_source {wanted.kind}",
                    f"the manifest declares {component.manifest.duration_kind}; the"
                    " lock takes the source from the manifest and adds only a limit",
                    "remove duration_source from the instance, or choose a component"
                    f" that declares {wanted.kind}",
                    VALIDITY,
                )
            )
    return result


def evaluator_rules(ctx: Context) -> list[Refusal]:
    """No evaluator in a run: evaluators are not hosts (S2 2.2).

    They run on run exports and checkpoints (S8), so a live run refuses them as
    instances and as dynamic instances. This also rules out connections from
    an evaluator and `run_ending` on one.
    """
    result = []
    for name, component, _ in ctx.uses():
        if component.manifest.category == "evaluator":
            result.append(
                Refusal(
                    "evaluator_in_run",
                    f"evaluator {name} in a run",
                    "an evaluator is not a host and not part of the causal schedule; "
                    "it reads run exports and checkpoints (S2 2.2, S8)",
                    "remove it from the run spec and run it on the run's run export",
                    ENGINEERING,
                )
            )
    return result


def request_rules(found: list[Link], ctx: Context) -> list[Refusal]:
    """Bound each possible sender's fan-out across the run and all templates."""
    capacities = {
        f"group {group.id}": group.max_instances for group in ctx.spec.dynamic_instances
    }
    result = []
    by_port: dict[tuple[str, str], int] = {}
    for link in found:
        if link.source.role != "request":
            continue
        sender = (
            link.owner if link.source_instance == INSTANCE else link.source_instance
        )
        key = (sender, link.connection.source.port)
        width = capacities[link.owner] if link.target_instance == INSTANCE else 1
        by_port[key] = by_port.get(key, 0) + width
    for (instance, port), count in sorted(by_port.items()):
        if count > 1:
            result.append(
                Refusal(
                    "request_fan_out_invalid",
                    f"request port {instance}.{port} with {count} possible receivers",
                    "a reply is delivered to the one requester, so a request has one"
                    " receiver (S3 3.4)",
                    "connect the request port to one receiver; use several request ports"
                    " for several receivers",
                    VALIDITY,
                )
            )
    for owner in sorted({link.owner for link in found}):
        result.extend(_reply_rules([link for link in found if link.owner == owner]))
    return result


def _reply_rules(found: list[Link]) -> list[Refusal]:
    """One route per request, distinguishable by replier, port and requester."""
    result = []
    requests = [link for link in found if link.source.role == "request"]
    replies = [link for link in found if link.source.role == "reply"]
    pairs: dict[tuple[str, str], int] = {}
    for link in requests:
        key = (link.source_instance, link.target_instance)
        pairs[key] = pairs.get(key, 0) + 1
    for link in replies:
        pairs.setdefault((link.target_instance, link.source_instance), 0)
    for (requester, replier), count in sorted(pairs.items()):
        ports = [
            link.connection.source.port
            for link in replies
            if (link.source_instance, link.target_instance) == (replier, requester)
        ]
        reverse = len(ports)
        if reverse != count or len(set(ports)) != reverse:
            result.append(
                Refusal(
                    "reply_connection_invalid",
                    f"{count} request connection(s) from {requester} to {replier} with"
                    f" {reverse} reply connection(s) back",
                    "every request connection needs exactly one reverse reply"
                    " connection, or the reply cannot be delivered (S3 3.4)",
                    f"remove the unmatched reply from {replier} to {requester}"
                    if not count
                    else f"connect a distinct reply output port of {replier} to a reply input port"
                    f" of {requester} for each request connection",
                    VALIDITY,
                )
            )
    return result


def order_names(ctx: Context) -> list[Refusal]:
    """Names in `priority(senders)` and receiver overrides must be instances (S4 4.7.2)."""
    order = ctx.spec.options.same_instant_order
    if order is None:
        return []
    result = []
    variants: list[tuple[str, OrderVariant]] = [("default", order.default)]
    for receiver, variant in sorted(order.receivers.items()):
        variants.append((f"receiver {receiver}", variant))
        if receiver not in ctx.spec.instances:
            result.append(
                _unknown_name(receiver, f"same_instant_order receiver {receiver}")
            )
    for where, variant in variants:
        for member in variant.priority:
            if member not in ctx.spec.instances:
                result.append(_unknown_name(member, f"priority list of {where}"))
    return result


def _unknown_name(name: str, where: str) -> Refusal:
    return Refusal(
        "same_instant_order_instance_unknown",
        f"{where} names {name!r}",
        f"{name!r} is not an instance of the run, so the order is not defined",
        "name instances of the run only",
        VALIDITY,
    )


def protocol_support(ctx: Context) -> tuple[list[Refusal], str | None, tuple[str, ...]]:
    """Protocol versions and features (S5 5.6), against the manifests and the framework.

    Returns the refusals, the highest `major.minor` that the framework and every
    component support, and the features that the run requires.
    """
    result: list[Refusal] = []
    common: dict[int, tuple[int, int]] = dict(ctx.support.versions)
    required: set[str] = set()
    for name, component, _ in ctx.uses():
        manifest = component.manifest
        declared = manifest.protocol.versions
        overlap = {
            major: (max(low, declared[major][0]), min(high, declared[major][1]))
            for major, (low, high) in ctx.support.versions.items()
            if major in declared
        }
        overlap = {m: r for m, r in overlap.items() if r[0] <= r[1]}
        if not overlap:
            result.append(
                Refusal(
                    "version_unsupported",
                    f"{name}: protocol versions {_versions(declared)}",
                    version_message("awere.host-protocol", _versions(declared)),
                    f"use hosts and a framework sharing a protocol range: host {_versions(declared)}; framework {_versions(ctx.support.versions)}",
                    ENGINEERING,
                )
            )
            continue
        common = {
            major: (max(common[major][0], low), min(common[major][1], high))
            for major, (low, high) in overlap.items()
            if major in common
            and max(common[major][0], low) <= min(common[major][1], high)
        }
        needs = set(manifest.needed_features())
        required |= needs
        for feature in sorted(needs - manifest.protocol.features):
            result.append(
                Refusal(
                    "protocol_feature_unsupported",
                    f"{name} requires protocol feature {feature}",
                    f"its manifest does not list {feature} among its supported features"
                    " (S5 5.6.1)",
                    f"add {feature} to the manifest's protocol features once the host"
                    " supports it",
                    ENGINEERING,
                )
            )
        for feature in sorted(needs - ctx.support.features):
            result.append(
                Refusal(
                    "protocol_feature_unsupported",
                    f"{name} requires protocol feature {feature}",
                    f"this framework does not implement {feature}",
                    f"use a component that does not need {feature}; real components"
                    " are not implemented",
                    ENGINEERING,
                )
            )
    if not result and not common and ctx.uses():
        result.append(
            Refusal(
                "version_unsupported",
                "no protocol version shared by every component",
                version_message(
                    "awere.host-protocol",
                    ", ".join(
                        _versions(c.manifest.protocol.versions)
                        for _, c, _ in ctx.uses()
                    ),
                ),
                "use hosts and framework sharing one protocol version: hosts "
                + "; ".join(
                    _versions(c.manifest.protocol.versions) for _, c, _ in ctx.uses()
                )
                + f"; framework {_versions(ctx.support.versions)}",
                ENGINEERING,
            )
        )
    version = None
    if common:
        major = max(common)
        version = f"{major}.{common[major][1]}"
    return result, version, tuple(sorted(required))


def _versions(versions: Mapping[int, tuple[int, int]]) -> str:
    return ", ".join(
        f"{major}.{low}" if low == high else f"{major}.{low}-{major}.{high}"
        for major, (low, high) in sorted(versions.items())
    )


def _level_refusals(where: str, level: str) -> list[Refusal]:
    if level in ("debug", "L2"):
        return []
    return [
        Refusal(
            "isolation_unavailable",
            where,
            f"isolation {level} is not available here (this implementation builds debug"
            " and L2)",
            "use debug or L2",
            RefusalClass.ENGINEERING,
        )
    ]


def isolation_levels(ctx: Context) -> list[Refusal]:
    """The isolation levels the run spec asks for, run-wide and of each instance and
    group, that this implementation does not build (S9 9.4: `debug` and L2 are built;
    `isolation_unavailable`)."""
    spec = ctx.spec
    result = _level_refusals("options.isolation", spec.options.isolation)
    launches = [
        (instance.isolation, f"instance {key}")
        for key, instance in spec.instances.items()
    ] + [(group.isolation, f"group {group.id}") for group in spec.dynamic_instances]
    for isolation, where in launches:
        if isolation is not None:
            result += _level_refusals(where, isolation)
    return result


def launcher_rules(ctx: Context) -> list[Refusal]:
    """The internal launcher `peer` is not one that a run spec may name."""
    if ctx.internal_launchers:
        return []
    spec = ctx.spec
    named = [
        (f"instance {name}", instance.launch.launcher)
        for name, instance in sorted(spec.instances.items())
    ] + [
        (f"group {group.id}", group.launch.launcher) for group in spec.dynamic_instances
    ]
    return [
        Refusal(
            "launcher_internal",
            f"the launch of {where}",
            "the launcher 'peer' is internal to the conformance suite, and a run spec"
            " cannot name it",
            "name the launcher kind 'local'",
            RefusalClass.ENGINEERING,
        )
        for where, launcher in named
        if launcher == "peer"
    ]


def data_bindings(ctx: Context) -> list[Refusal]:
    """Only declared bound entries can be bound; every required entry is bound."""
    result: list[Refusal] = []
    uses = [
        (name, i.component, i.data_bindings)
        for name, i in sorted(ctx.spec.instances.items())
    ]
    uses += [
        (f"group {g.id}", g.component, g.data_bindings)
        for g in ctx.spec.dynamic_instances
    ]
    for name, component_key, bindings in uses:
        component = ctx.components.get(component_key)
        if component is None:
            continue
        declared = {
            entry.name: entry for entry in component.manifest.data if entry.bound
        }
        for key in sorted(bindings.keys() - declared.keys()):
            result.append(
                Refusal(
                    "data_binding_undeclared",
                    f"the data binding {key} of {name}",
                    f"the component declares no bound data entry {key}",
                    "remove the binding or declare a bound data entry and pack again",
                    VALIDITY,
                )
            )
        for key, entry in sorted(declared.items()):
            if not entry.optional and key not in bindings:
                result.append(
                    Refusal(
                        "data_binding_missing",
                        f"the data entry {key} of {name}",
                        "the required bound data entry has no binding",
                        f"bind {key} through data_bindings in the run spec",
                        VALIDITY,
                    )
                )
    return result


def isolation_rules(ctx: Context) -> list[Refusal]:
    """What the requested levels mean for each component, on any machine (S9 9.4.2 and 9.4.6). Refuse a level below the component's floor or an absolute
    mount without a sandbox.
    An image at `debug` is decided with the invocation (`image_without_sandbox`)."""
    spec = ctx.spec
    result: list[Refusal] = []
    uses = [
        (name, instance.isolation, instance.launch, instance.component)
        for name, instance in sorted(spec.instances.items())
    ] + [
        (f"group {group.id}", group.isolation, group.launch, group.component)
        for group in spec.dynamic_instances
    ]
    for name, isolation, launch, component_key in uses:
        level = isolation or spec.options.isolation
        rank = ISOLATION_LEVELS.index(level)
        component = ctx.components.get(component_key)
        if component is None:
            continue
        manifest = component.manifest
        floor = manifest.min_isolation or ("L2" if manifest.image else "debug")
        below = rank < ISOLATION_LEVELS.index(floor)
        if below and not (level == "debug" and not manifest.min_isolation):
            result.append(
                Refusal(
                    "isolation_below_minimum",
                    f"the isolation of {name}",
                    f"its component needs at least {floor}, and the run asks {level}",
                    f"run it at {floor} or above",
                    RefusalClass.VALIDITY,
                )
            )
        absolute = [
            entry.name for entry in manifest.data if entry.absolute and not entry.bound
        ]
        if absolute and rank < ISOLATION_LEVELS.index("L2"):
            result.append(_no_sandbox(name, level, f"the data entry {absolute[0]}"))
    return result


def _no_sandbox(name: str, level: str, what: str) -> Refusal:
    return Refusal(
        "data_mount_unsupported",
        f"the mounts of {name}",
        f"{what} is mounted at an absolute location, which needs a sandbox, and"
        f" {level} has none",
        "run it at L2, declare a bound data entry, or use a relative packaged data mount",
        RefusalClass.ENGINEERING,
    )


def dynamic_instance_rules(ctx: Context) -> list[Refusal]:
    """One manager, an instance of the run, and a max_instances of at least 1 (S3 3.8).

    A fixed instance may not take the name of a dynamic instance of a group.
    """
    result = []
    for group in ctx.spec.dynamic_instances:
        if group.id in ctx.spec.instances:
            result.append(
                Refusal(
                    "dynamic_instance_name_taken",
                    f"group {group.id}",
                    "the group id is also the name of a static instance",
                    "rename the group or the instance",
                    VALIDITY,
                )
            )
        if len(group.managers) != 1:
            result.append(
                Refusal(
                    "dynamic_instance_managers_invalid",
                    f"group {group.id} with {len(group.managers)} managers",
                    "a group has exactly one manager, so that its"
                    " max_instances, removals and instance ids follow one manager's"
                    " decisions and never the order of other components' calls",
                    "name one manager, or split the group into one group per manager",
                    VALIDITY,
                )
            )
        for manager in group.managers:
            if manager not in ctx.spec.instances:
                result.append(
                    Refusal(
                        "dynamic_instance_manager_unknown",
                        f"group {group.id} with manager {manager!r}",
                        f"{manager!r} is not an instance of the run",
                        "name instances of the run as managers",
                        VALIDITY,
                    )
                )
        if group.max_instances < 1:
            result.append(
                Refusal(
                    "max_instances_invalid",
                    f"group {group.id} with max_instances {group.max_instances}",
                    "a group holds at least one dynamic instance",
                    "set the max_instances to 1 or more",
                    VALIDITY,
                )
            )
        form = re.compile(rf"{re.escape(group.id)}-[1-9][0-9]*", re.ASCII)
        for name in sorted(ctx.spec.instances):
            if form.fullmatch(name):
                result.append(
                    Refusal(
                        "dynamic_instance_name_taken",
                        f"instance {name}",
                        f"{name!r} has the form of a dynamic instance of group"
                        f" {group.id!r}, and an add would take its name",
                        "rename the instance",
                        VALIDITY,
                    )
                )
    return result


def known_bad_list(ctx: Context) -> tuple[list[Refusal], list[Notice]]:
    """Components on the known-bad list: `refuse` refuses, `warn` gives a notice."""
    refusals: list[Refusal] = []
    notices: list[Notice] = []
    for name, component, _ in ctx.uses():
        entry = ctx.known_bad.lookup(
            component.package_digest, ctx.support.framework_version
        )
        if entry is None:
            continue
        if entry.policy == "refuse":
            refusals.append(
                Refusal(
                    "known_bad_refused",
                    f"{name}: component {component.package_digest} is on the known-bad list",
                    entry.effect,
                    entry.fix,
                    VALIDITY,
                )
            )
        else:
            notices.append(
                Notice(
                    "known_bad_warn",
                    f"component {component.package_digest} is on the known-bad list:"
                    f" {entry.effect}. Fix: {entry.fix}",
                    (name,),
                )
            )
    return refusals, notices


def validated_configs(ctx: Context) -> tuple[dict[str, JsonValue], list[Refusal]]:
    """Validate every instance's config against its `config_schema` (S2 2.3).

    Returns the configs with the schema defaults applied, and the refusals.
    """
    values: dict[str, JsonValue] = {}
    refusals: list[Refusal] = []
    for name, instance in sorted(ctx.spec.instances.items()):
        component = ctx.components.get(instance.component)
        if component is None:
            continue
        schema = ctx.schemas.get(component.manifest.config_schema)
        if schema is None:
            continue
        try:
            values[name] = validate(schema, instance.config)
        except (ValidationError, ValueError) as error:
            where = error.pointer if isinstance(error, ValidationError) else ""
            refusals.append(
                Refusal(
                    "config_invalid",
                    f"config of instance {name} at {where or '/'}",
                    str(error),
                    f"change the config to conform to {component.manifest.config_schema}",
                    VALIDITY,
                )
            )
    return values, refusals


def times_after_the_end(ctx: Context) -> list[Refusal]:
    """A checkpoint after the logical end, or an injection at or after it, never
    happens (at the end's own position the end is processed before an injection),
    and while it is pending it turns a quiescent end into `end_time` (S4 4.12.1)."""
    options = ctx.spec.options
    end = options.end.logical_end
    if end is None:
        return []
    result = []
    late = [("checkpoint", at, "up to") for at in options.checkpoints if at > end]
    late += [("injection", i.at, "before") for i in options.injections if i.at >= end]
    for kind, at, bound in late:
        result.append(
            Refusal(
                f"{kind}_after_end",
                f"a {kind} at {format_duration(at)} s",
                f"the logical end of the run is {format_duration(end)} s, so the "
                f"{kind} would never happen",
                f"give the {kind} a time {bound} the logical end, or move the logical end",
                VALIDITY,
            )
        )
    # The automatic grid represents every period and injection exactly. For
    # an explicit grid round each duration before applying the sampling period.
    timebase = options.timebase
    try:
        limit = end if timebase is None else to_ticks(end, timebase).rounded
    except DurationError:
        return result  # Lock building reports an unrepresentable end.
    rounded = []
    for item in options.injections:
        if item.at >= end:
            continue
        instance = ctx.spec.instances.get(item.instance)
        period = instance.sampled_period if instance else None
        effective = item.at
        if timebase is not None:
            effective = to_ticks(effective, timebase).rounded
            if period is not None:
                try:
                    period = to_ticks(period, timebase).rounded
                except DurationError:
                    continue  # Lock building reports an unrepresentable period.
        if period is not None:
            effective = math.ceil(effective / period) * period
        if effective >= limit:
            rounded.append(
                f"{item.instance}.{item.port} at {format_duration(item.at)} s"
            )
    if rounded:
        where = (
            f"{format_duration(end)} s"
            if timebase is None
            else f"tick {limit * timebase} at timebase {timebase}"
        )
        result.append(
            Refusal(
                "injection_after_end",
                "planned injections " + ", ".join(rounded),
                f"after rounding and sampling these inputs fall at or after the logical end at {where}",
                "give each injection a time that falls before the end tick, or move "
                "the logical end",
                VALIDITY,
            )
        )
    return result


def validated_injections(ctx: Context) -> tuple[list[JsonValue], list[Refusal]]:
    """Check each planned injection's target and value (S6A A.3 Options, S6 6.6).

    Returns the values with defaults applied, in the order of the run spec.
    """
    values: list[JsonValue] = []
    refusals: list[Refusal] = []
    for index, injection in enumerate(ctx.spec.options.injections):
        where = f"injection {index} into {injection.instance}.{injection.port}"
        instance = ctx.spec.instances.get(injection.instance)
        if instance is None:
            refusals.append(
                Refusal(
                    "injection_invalid",
                    where,
                    f"{injection.instance!r} is not an instance of the run",
                    "inject into an instance of the run",
                    VALIDITY,
                )
            )
            values.append(injection.value)
            continue
        component = ctx.components.get(instance.component)
        if component is None:
            values.append(injection.value)
            continue
        port = component.manifest.port(injection.port)
        if port is None or port.direction != "in":
            refusals.append(
                Refusal(
                    "injection_invalid",
                    where,
                    "the target is not an input port of the instance",
                    "inject into an input port that the manifest declares",
                    VALIDITY,
                )
            )
            values.append(injection.value)
            continue
        schema = ctx.schemas.get(port.schema)
        try:
            if schema is None:
                raise ValueError("schema not loaded")
            objects = find_objects(schema, injection.value)
            if objects:
                refusals.append(
                    Refusal(
                        "injection_invalid",
                        where,
                        f"the value holds an object at {objects[0][0] or 'its root'}; "
                        "an injection carries plain data, and an object reference in "
                        "it would name no object of the run (S5 5.7.2)",
                        f"inject a value without objects, or send objects from a "
                        f"component; {port.schema} declares objects",
                        VALIDITY,
                    )
                )
                values.append(injection.value)
                continue
            values.append(validate(schema, injection.value))
        except (ValidationError, ValueError) as error:
            refusals.append(
                Refusal(
                    "injection_invalid",
                    where,
                    f"the value does not conform to {port.schema}: {error}",
                    f"inject a value that conforms to {port.schema}",
                    VALIDITY,
                )
            )
            values.append(injection.value)
    return values, refusals


# Notices -------------------------------------------------------------------------


def _causal_instances(ctx: Context) -> list[str]:
    return [
        name
        for name in sorted(ctx.spec.instances)
        if (component := ctx.instance_component(name)) is not None
        and component.manifest.category == "causal"
    ]


def graph_notices(ctx: Context, found: list[Link]) -> list[Notice]:
    """Zero-lookahead cycles and reconvergent zero-delay paths (S4 4.7.1)."""
    nodes = _causal_instances(ctx)
    zero = {
        name
        for name in nodes
        if (component := ctx.instance_component(name)) is not None
        and component.manifest.lookahead == 0
    }
    edges = [
        (link.source_instance, link.target_instance)
        for link in found
        if link.owner == "run"
        and link.source_instance in nodes
        and link.target_instance in nodes
    ]
    notices = [
        Notice(
            "zero_lookahead_cycle",
            f"instances {', '.join(cycle)} form a cycle in which every lookahead is 0;"
            " they react within one instant (S4 4.7.1)",
            tuple(cycle),
        )
        for cycle in graph.zero_lookahead_cycles(nodes, edges, zero)
    ]
    notices.extend(
        Notice(
            "reconvergent_zero_delay",
            f"inputs from {sender} reach {receiver} at one instant along different"
            " zero-delay paths; they arrive in causal-depth order, so model a delay where"
            " the order matters (S4 4.7.1)",
            (sender, receiver),
        )
        for sender, receiver in graph.reconvergent_pairs(nodes, edges, zero)
    )
    return notices


def model_duration_in_real_time(ctx: Context) -> list[Notice]:
    """The declared-duration notice (S6 6.6; see S4 in notes/DEFERRED.md)."""
    if not ctx.real_time:
        return []
    return [
        Notice(
            "declared_duration_real_time",
            f"instance {name} has declared durations; in a real_time run every output"
            " is stamped on arrival and the reported t_end is recorded but not used"
            " (S6 6.6)",
            (name,),
        )
        for name, component, instance in ctx.uses()
        if instance is not None
        and component.manifest.driving == "advance"
        and component.manifest.duration_kind == "declared"
    ]


PORT_UNCONNECTED = "port_unconnected"


def unconnected_ports(ctx: Context) -> list[Notice]:
    """Ports of causal instances that no connection or injection uses."""
    used: set[tuple[str, str]] = set()
    for connection in ctx.spec.connections:
        used.add((connection.source.instance, connection.source.port))
        used.add((connection.target.instance, connection.target.port))
    for group in ctx.spec.dynamic_instances:
        for connection in group.connections:
            for end in (connection.source, connection.target):
                if end.instance != INSTANCE:
                    used.add((end.instance, end.port))
    for injection in ctx.spec.options.injections:
        used.add((injection.instance, injection.port))
    managers = {r for p in ctx.spec.dynamic_instances for r in p.managers}
    notices = []
    for name in _causal_instances(ctx):
        component = ctx.instance_component(name)
        assert component is not None
        for port in component.manifest.ports:
            if (name, port.name) in used:
                continue
            if name in managers and port.schema.id in DYNAMIC_INSTANCE_SCHEMAS:
                continue
            notices.append(
                Notice(
                    PORT_UNCONNECTED,
                    f"port {name}.{port.name} has no connection",
                    (f"{name}.{port.name}",),
                )
            )
    return notices


def snapshot_unavailable(ctx: Context) -> list[Notice]:
    """An instance whose manifest declares `snapshot: false` is captured as `none`:
    its checkpoints cannot be restored or derived from (S10 10.8), and it has no
    catch-up from a snapshot (S10 10.6)."""
    notices = []
    for name in _causal_instances(ctx):
        component = ctx.instance_component(name)
        assert component is not None
        if not component.manifest.snapshot:
            notices.append(
                Notice(
                    "snapshot_unavailable",
                    f"instance {name} declares snapshot: false; restore and derive "
                    "from a checkpoint of this run will be refused, and a catch-up "
                    "replays it from the start of the run (set snapshot: true in the "
                    "manifest if the component can be captured)",
                    (name,),
                )
            )
    return notices


def may_not_terminate(ctx: Context) -> list[Notice]:
    """No logical end, no `max_messages` and no run-ending component (S4 4.12.1)."""
    end = ctx.spec.options.end
    if (
        end.logical_end is not None
        or end.max_messages_total is not None
        or end.max_messages_per_instance is not None
        or any(instance.run_ending for instance in ctx.spec.instances.values())
    ):
        return []
    return [
        Notice(
            "run_may_not_terminate",
            "the run has no logical end time, no max_messages and no run-ending"
            " component, so it may not terminate (S4 4.12.1)",
        )
    ]
