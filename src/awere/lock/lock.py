"""The lock of framework contract 1.0 (spec S6 6.2-6.3).

A lock is the resolved, immutable, digest-bound configuration of a run: components by
package_digest and manifest digest, schemas by digest, the timebase, and every setting
explicit. It is canonical `awere-json-1`; `Lock.digest` identifies it. Durations are
written as `{"seconds": "n/d", "ticks": N}`: the lock records both the reported value
and the value rounded up to the tick grid (S4 4.2 item 3).

Engineering settings (S6 6.5) are never part of a lock.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import cast

from awere.base.canonical import (
    INTEGER_MAX,
    JsonValue,
    canonical_bytes,
    parse_json_bytes,
)
from awere.base.digest import sha256_text
from awere.base.duration import DurationError, format_duration, to_ticks
from awere.base.hosts import route_host_problem
from awere.base.lock.credentials import (
    CredentialIdentity,
    credential_grants,
    credential_identities,
)
from awere.base.lock.defaults import DIRECTORY_BYTES, WATCHDOG_CALLS
from awere.base.lock.manifest import (
    CATEGORIES,
    DATA_NAME,
    DRIVING,
    DURATION_SOURCES,
    PORT_KINDS,
    RETRIES,
    read_host_command,
)
from awere.base.lock.reading import (
    DeclarationError,
    ascending,
    boolean,
    choice,
    digest,
    duration,
    endpoint,
    extension_members,
    integer,
    join,
    mapping,
    members,
    name,
    names,
    read_extensions,
    read_format,
    sequence,
    text,
)
from awere.lock.runspec import (
    FAILURE_PRESETS,
    ISOLATION_LEVELS,
    OrderVariant,
    _duration_source,
    order_variant,
    read_network,
    read_network_bindings,
    read_routes,
)

LOCK_FORMAT = "awere.lock"
LOCK_FORMAT_VERSION = 1
"""The current lock format that planning writes and the reader accepts."""


_SCHEMA_KEY = re.compile(r"[^@]+@(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", re.ASCII)


@dataclass(frozen=True, slots=True)
class LockedDuration:
    """A duration with the author's exact value and the rounded tick count."""

    seconds: Fraction
    ticks: int

    def to_document(self) -> dict[str, JsonValue]:
        return {"seconds": format_duration(self.seconds), "ticks": self.ticks}


@dataclass(frozen=True, slots=True)
class LockedComponent:
    """A component by package digest and manifest digest (S6 6.3.2)."""

    package_digest: str
    manifest: str


@dataclass(frozen=True, slots=True)
class LockedLaunch:
    """The launch spec of an instance (S5 5.2.1) with the package digest."""

    launcher: str
    package_digest: str
    cpu: int
    gpu: int
    memory_mib: int | None
    environment: Mapping[str, str]
    placement: str | None
    host: tuple[str, ...]
    """The host command that the component's manifest declares (S2 2.3): a program
    relative to the package_digest and its fixed arguments."""


@dataclass(frozen=True, slots=True)
class LockedInstance:
    """One instance with every default explicit (S6 6.3.2)."""

    component: LockedComponent
    category: str
    driving: str
    lookahead: LockedDuration
    config: JsonValue
    run_ending: bool
    retry: str
    watchdog: Mapping[str, int | None]
    launch: LockedLaunch
    credentials: Mapping[str, str]
    duration_source: str
    concurrency_limit: int | None
    sampled_period: LockedDuration | None = None
    """None is `continuous`."""
    allow_insecure_credentials: bool = False
    isolation: str = "debug"
    """The requested level (S6B); not causal."""
    network: tuple[str, ...] = ()
    """The routes granted, sorted."""
    network_bindings: Mapping[str, str] = field(default_factory=dict)
    data_bindings: Mapping[str, Mapping[str, JsonValue]] = field(default_factory=dict)
    port_kinds: Mapping[str, str] | None = None
    """The manifest's ports that are not plain message ports, by kind (S6B B.2)."""
    deterministic: bool | None = None
    """The manifest's `deterministic` declaration (S2 2.3)."""


@dataclass(frozen=True, slots=True)
class LockedConnection:
    source: str
    target: str


@dataclass(frozen=True, slots=True)
class LockedDynamicGroup:
    """A group of dynamic instances (S3 3.8)."""

    id: str
    component: LockedComponent
    connections: tuple[LockedConnection, ...]
    max_instances: int
    managers: tuple[str, ...]
    launch: LockedLaunch
    """How dynamic instances are launched (S5 5.2.1): launcher, resources, environment."""
    credentials: Mapping[str, str]
    """The credential needs granted to every dynamic instance (a subset of the manifest's)."""
    watchdog: Mapping[str, int | None]
    """The watchdog limits of every dynamic instance: the defaults with the run-wide
    `options.watchdog` (S6A A.3 Watchdog); the same call types as an instance's."""
    allow_insecure_credentials: bool = False
    isolation: str = "debug"
    """The requested level of every dynamic instance (S6B); not causal."""
    network: tuple[str, ...] = ()
    """The routes granted to every dynamic instance, sorted."""
    network_bindings: Mapping[str, str] = field(default_factory=dict)
    data_bindings: Mapping[str, Mapping[str, JsonValue]] = field(default_factory=dict)
    lookahead: LockedDuration | None = None
    """The component's lookahead at the lock's timebase."""
    duration_source: str | None = None
    """The component's duration source kind; None as for `lookahead`."""
    port_kinds: Mapping[str, str] | None = None
    """As an instance's."""
    deterministic: bool | None = None
    """As an instance's."""
    retry: str = "none"
    """Resolved retry policy shared by all members of this group."""


@dataclass(frozen=True, slots=True)
class LockedOrder:
    """`same_instant_order` with the recorded seed (S4 4.7.2)."""

    seed: int
    default: OrderVariant
    receivers: Mapping[str, OrderVariant]


@dataclass(frozen=True, slots=True)
class LockedInjection:
    at: LockedDuration
    instance: str
    port: str
    value: JsonValue


@dataclass(frozen=True, slots=True)
class LockedEnd:
    """The end conditions (S4 4.12.1)."""

    logical_end: LockedDuration | None = None
    max_messages_total: int | None = None
    max_messages_per_instance: int | None = None
    max_microsteps_per_instant: int | None = None


@dataclass(frozen=True, slots=True)
class Lock:
    """A resolved run (S6 6.3)."""

    clock: str
    pacing: LockedDuration | None
    timebase: int
    end: LockedEnd
    checkpoints: tuple[LockedDuration, ...]
    injections: tuple[LockedInjection, ...]
    same_instant_order: LockedOrder
    failure_preset: str
    recording_messages: str
    durability: str
    instances: Mapping[str, LockedInstance]
    connections: tuple[LockedConnection, ...]
    schemas: Mapping[str, str]
    dynamic_instances: tuple[LockedDynamicGroup, ...]
    protocol_version: str
    protocol_features: tuple[str, ...]
    credential_identities: Mapping[str, CredentialIdentity] = field(
        default_factory=dict
    )
    metadata: Mapping[str, JsonValue] = field(default_factory=dict)
    annotations: Mapping[str, JsonValue] = field(default_factory=dict)
    network: Mapping[str, JsonValue] = field(default_factory=dict)
    """Packages and routes, resolved (S6B); empty without network."""
    snapshot_directory_bytes: int = DIRECTORY_BYTES
    """The most that one capture of an instance's snapshot directories keeps (S6B)."""
    _read_bytes: bytes | None = field(
        default=None, init=False, repr=False, compare=False
    )
    """Canonical identity of an accepted document. Replacing a lock builds a new one."""

    def to_document(self) -> dict[str, JsonValue]:
        """The lock as a canonical-JSON document."""
        if self._read_bytes is not None:
            return cast(dict[str, JsonValue], parse_json_bytes(self._read_bytes))
        version = self.version
        clock: dict[str, JsonValue] = {"kind": self.clock}
        if self.pacing is not None:
            clock["pacing"] = self.pacing.to_document()
        result: dict[str, JsonValue] = {
            "format": LOCK_FORMAT,
            "version": version,
            "credential_identities": {
                key: value.to_document()
                for key, value in sorted(self.credential_identities.items())
            },
            "clock": clock,
            "timebase": self.timebase,
            "end": _end_document(self.end),
            "checkpoints": [item.to_document() for item in self.checkpoints],
            "injections": [
                {
                    "at": item.at.to_document(),
                    "instance": item.instance,
                    "port": item.port,
                    "value": item.value,
                }
                for item in self.injections
            ],
            "same_instant_order": {
                "seed": self.same_instant_order.seed,
                "default": _variant_document(self.same_instant_order.default),
                "receivers": {
                    key: _variant_document(value)
                    for key, value in sorted(self.same_instant_order.receivers.items())
                },
            },
            "failure_preset": self.failure_preset,
            "recording": {"messages": self.recording_messages},
            "durability": self.durability,
            "snapshot_directory_bytes": self.snapshot_directory_bytes,
            "instances": {
                key: _instance_document(value)
                for key, value in sorted(self.instances.items())
            },
            "connections": [_connection_document(item) for item in self.connections],
            "schemas": dict(sorted(self.schemas.items())),
            "dynamic_instances": [
                _group_document(item) for item in self.dynamic_instances
            ],
            "network": dict(self.network),
            "protocol": {
                "version": self.protocol_version,
                "features": list(self.protocol_features),
            },
        }
        result.update(extension_members(self.metadata, self.annotations))
        return result

    @property
    def version(self) -> int:
        """The current lock version, with all scheduling declarations present."""
        items = (*self.instances.values(), *self.dynamic_instances)
        if any(item.port_kinds is None for item in items) or any(
            group.lookahead is None or group.duration_source is None
            for group in self.dynamic_instances
        ):
            raise ValueError("the lock requires every scheduling member")
        return LOCK_FORMAT_VERSION

    def canonical_bytes(self) -> bytes:
        return (
            self._read_bytes
            if self._read_bytes is not None
            else canonical_bytes(self.to_document())
        )

    @property
    def digest(self) -> str:
        """The lock digest: SHA-256 of its canonical encoding (S6 6.2 item 5)."""
        return sha256_text(self.canonical_bytes())

    @classmethod
    def from_document(cls, document: JsonValue) -> Lock:
        """Read a current lock strictly, preserving its canonical digest."""
        return cls._read(deepcopy(document))

    @classmethod
    def _read(cls, document: JsonValue) -> Lock:
        body = members(
            read_format(
                document,
                "",
                LOCK_FORMAT,
                LOCK_FORMAT_VERSION,
            ),
            "",
            required=(
                "format",
                "version",
                "credential_identities",
                "clock",
                "timebase",
                "end",
                "checkpoints",
                "injections",
                "same_instant_order",
                "failure_preset",
                "recording",
                "durability",
                "snapshot_directory_bytes",
                "instances",
                "connections",
                "schemas",
                "dynamic_instances",
                "network",
                "protocol",
            ),
            optional=("metadata", "annotations"),
        )
        timebase = integer(body["timebase"], "/timebase", minimum=1)
        clock = members(
            body["clock"], "/clock", required=("kind",), optional=("pacing",)
        )
        kind = choice(clock["kind"], "/clock/kind", ("logical", "real_time"))
        if (kind == "real_time") != ("pacing" in clock):
            raise DeclarationError("/clock", "exactly 'real_time' has a pacing")
        instances = mapping(body["instances"], "/instances")
        order = members(
            body["same_instant_order"],
            "/same_instant_order",
            required=("seed", "default", "receivers"),
        )
        recording = members(body["recording"], "/recording", required=("messages",))
        protocol = members(
            body["protocol"], "/protocol", required=("version", "features")
        )
        metadata, annotations = read_extensions(body, "")
        protocol_version = text(protocol["version"], "/protocol/version")
        if re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", protocol_version) is None:
            raise DeclarationError(
                "/protocol/version", "expected canonical major.minor"
            )
        checkpoints = tuple(
            _locked(item, join("/checkpoints", index), timebase)
            for index, item in enumerate(sequence(body["checkpoints"], "/checkpoints"))
        )
        ascending([item.seconds for item in checkpoints], "/checkpoints", "checkpoints")
        lock = cls(
            credential_identities=credential_identities(
                body["credential_identities"],
                "/credential_identities",
            ),
            clock=kind,
            pacing=_locked(clock["pacing"], "/clock/pacing", timebase)
            if "pacing" in clock
            else None,
            timebase=timebase,
            end=_end(body["end"], "/end", timebase),
            checkpoints=checkpoints,
            injections=tuple(
                _injection(item, join("/injections", index), timebase)
                for index, item in enumerate(
                    sequence(body["injections"], "/injections")
                )
            ),
            same_instant_order=LockedOrder(
                seed=integer(
                    order["seed"],
                    "/same_instant_order/seed",
                    minimum=0,
                    maximum=INTEGER_MAX,
                ),
                default=order_variant(order["default"], "/same_instant_order/default"),
                receivers={
                    name(
                        key, join("/same_instant_order/receivers", key)
                    ): order_variant(item, join("/same_instant_order/receivers", key))
                    for key, item in mapping(
                        order["receivers"], "/same_instant_order/receivers"
                    ).items()
                },
            ),
            failure_preset=choice(
                body["failure_preset"], "/failure_preset", FAILURE_PRESETS
            ),
            recording_messages=choice(
                recording["messages"], "/recording/messages", ("full", "digest")
            ),
            durability=choice(
                body["durability"], "/durability", ("consistent_prefix", "strict")
            ),
            snapshot_directory_bytes=integer(
                body["snapshot_directory_bytes"],
                "/snapshot_directory_bytes",
                minimum=1,
            ),
            instances={
                name(key, join("/instances", key)): _instance(
                    item, join("/instances", key), timebase
                )
                for key, item in instances.items()
            },
            connections=tuple(
                _connection(item, join("/connections", index))
                for index, item in enumerate(
                    sequence(body["connections"], "/connections")
                )
            ),
            schemas={
                _schema_key(key): digest(item, join("/schemas", key))
                for key, item in mapping(body["schemas"], "/schemas").items()
            },
            dynamic_instances=tuple(
                _group(
                    item,
                    join("/dynamic_instances", index),
                    timebase,
                )
                for index, item in enumerate(
                    sequence(body["dynamic_instances"], "/dynamic_instances")
                )
            ),
            protocol_version=protocol_version,
            protocol_features=names(protocol["features"], "/protocol/features"),
            metadata=metadata,
            annotations=annotations,
            network=read_network(body["network"], "/network"),
        )
        for index, group in enumerate(lock.dynamic_instances):
            if group.id in lock.instances:
                raise DeclarationError(
                    f"/dynamic_instances/{index}/id",
                    f"group id {group.id!r} is also a static instance name",
                )
        routes = cast(
            Mapping[str, Mapping[str, object]], lock.network.get("routes", {})
        )
        for key, route in routes.items():
            if problem := route_host_problem(key, route.get("private") is True):
                raise DeclarationError(join("/network/routes", key), problem)
        for index, connection in enumerate(lock.connections):
            for end in (connection.source, connection.target):
                if end.partition(".")[0] not in lock.instances:
                    raise DeclarationError(
                        join("/connections", index), f"no instance in {end!r}"
                    )
        object.__setattr__(lock, "_read_bytes", canonical_bytes(document))
        return lock


def _read_locked_data_bindings(
    value: object, path: str
) -> dict[str, Mapping[str, JsonValue]]:
    """Read the digest and path forms of the locked data source (S6B)."""
    found: dict[str, Mapping[str, JsonValue]] = {}
    for key, item in sorted(mapping(value, path).items()):
        where = join(path, key)
        if not DATA_NAME.fullmatch(key):
            raise DeclarationError(where, "a data entry name is [a-z][a-z0-9-]*")
        source = members(item, where, optional=("digest", "path"))
        if not source:
            raise DeclarationError(where, "a data source has a digest or a path")
        if "digest" in source:
            digest(source["digest"], join(where, "digest"))
        if "path" in source:
            text(source["path"], join(where, "path"))
        found[key] = source
    return found


def _schema_key(key: str) -> str:
    if _SCHEMA_KEY.fullmatch(key) is None:
        raise DeclarationError(join("/schemas", key), "expected a key 'id@major.minor'")
    return key


def _locked(value: object, path: str, timebase: int) -> LockedDuration:
    body = members(value, path, required=("seconds", "ticks"))
    seconds = duration(body["seconds"], join(path, "seconds"))
    ticks = integer(body["ticks"], join(path, "ticks"), minimum=0)
    try:
        expected = to_ticks(seconds, timebase).ticks
    except DurationError as error:
        raise DeclarationError(path, str(error)) from None
    if ticks != expected:
        raise DeclarationError(
            join(path, "ticks"),
            f"{format_duration(seconds)} s is {expected} ticks at timebase {timebase}",
        )
    return LockedDuration(seconds, ticks)


def _end_document(end: LockedEnd) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    if end.logical_end is not None:
        result["logical_end"] = end.logical_end.to_document()
    limits: dict[str, JsonValue] = {}
    if end.max_messages_total is not None:
        limits["total"] = end.max_messages_total
    if end.max_messages_per_instance is not None:
        limits["per_instance"] = end.max_messages_per_instance
    if limits:
        result["max_messages"] = limits
    if end.max_microsteps_per_instant is not None:
        result["max_microsteps_per_instant"] = end.max_microsteps_per_instant
    return result


def _end(value: object, path: str, timebase: int) -> LockedEnd:
    body = members(
        value,
        path,
        optional=("logical_end", "max_messages", "max_microsteps_per_instant"),
    )
    limits = members(
        body.get("max_messages", {}),
        join(path, "max_messages"),
        optional=("total", "per_instance"),
    )
    if "max_messages" in body and not limits:
        raise DeclarationError(join(path, "max_messages"), "an empty limit is omitted")
    where = join(path, "max_messages")
    return LockedEnd(
        logical_end=_locked(body["logical_end"], join(path, "logical_end"), timebase)
        if "logical_end" in body
        else None,
        max_messages_total=integer(limits["total"], join(where, "total"), minimum=1)
        if "total" in limits
        else None,
        max_messages_per_instance=integer(
            limits["per_instance"], join(where, "per_instance"), minimum=1
        )
        if "per_instance" in limits
        else None,
        max_microsteps_per_instant=integer(
            body["max_microsteps_per_instant"],
            join(path, "max_microsteps_per_instant"),
            minimum=1,
        )
        if "max_microsteps_per_instant" in body
        else None,
    )


def _variant_document(variant: OrderVariant) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {"kind": variant.kind}
    if variant.kind == "priority":
        result["senders"] = list(variant.priority)
    return result


def _injection(value: object, path: str, timebase: int) -> LockedInjection:
    body = members(value, path, required=("at", "instance", "port", "value"))
    return LockedInjection(
        at=_locked(body["at"], join(path, "at"), timebase),
        instance=name(body["instance"], join(path, "instance")),
        port=name(body["port"], join(path, "port")),
        value=body["value"],
    )


def _connection_document(connection: LockedConnection) -> dict[str, JsonValue]:
    return {"from": connection.source, "to": connection.target}


def _connection(value: object, path: str) -> LockedConnection:
    body = members(value, path, required=("from", "to"))
    source = ".".join(endpoint(body["from"], join(path, "from")))
    target = ".".join(endpoint(body["to"], join(path, "to")))
    return LockedConnection(source, target)


def _component_document(component: LockedComponent) -> dict[str, JsonValue]:
    return {"package_digest": component.package_digest, "manifest": component.manifest}


def _component(value: object, path: str) -> LockedComponent:
    body = members(value, path, required=("package_digest", "manifest"))
    return LockedComponent(
        digest(body["package_digest"], join(path, "package_digest")),
        digest(body["manifest"], join(path, "manifest")),
    )


def _launch_document(launch: LockedLaunch) -> dict[str, JsonValue]:
    resources: dict[str, JsonValue] = {"cpu": launch.cpu, "gpu": launch.gpu}
    if launch.memory_mib is not None:
        resources["memory_mib"] = launch.memory_mib
    document: dict[str, JsonValue] = {
        "launcher": launch.launcher,
        "package_digest": launch.package_digest,
        "resources": resources,
        "environment": dict(sorted(launch.environment.items())),
        "host": list(launch.host),
    }
    if launch.placement is not None:
        document["placement"] = launch.placement
    return document


def _instance_document(instance: LockedInstance) -> dict[str, JsonValue]:
    launch_document = _launch_document(instance.launch)
    source: dict[str, JsonValue] = {"kind": instance.duration_source}
    if instance.concurrency_limit is not None:
        source["concurrency_limit"] = instance.concurrency_limit
    acceptance: dict[str, JsonValue] = (
        {"kind": "continuous"}
        if instance.sampled_period is None
        else {"kind": "sampled", "period": instance.sampled_period.to_document()}
    )
    result: dict[str, JsonValue] = {
        "component": _component_document(instance.component),
        "category": instance.category,
        "driving": instance.driving,
        "lookahead": instance.lookahead.to_document(),
        "config": instance.config,
        "input_acceptance": acceptance,
        "run_ending": instance.run_ending,
        "retry": instance.retry,
        "watchdog": {key: instance.watchdog[key] for key in WATCHDOG_CALLS},
        "launch": launch_document,
        "credentials": dict(sorted(instance.credentials.items())),
        "allow_insecure_credentials": instance.allow_insecure_credentials,
        "isolation": instance.isolation,
        "network": list(instance.network),
        "duration_source": source,
    }
    result["network_bindings"] = dict(sorted(instance.network_bindings.items()))
    result["data_bindings"] = {
        key: dict(value) for key, value in sorted(instance.data_bindings.items())
    }
    result.update(_recorded_document(instance.port_kinds, instance.deterministic))
    return result


def _recorded_document(
    port_kinds: Mapping[str, str] | None, deterministic: bool | None
) -> dict[str, JsonValue]:
    """`port_kinds` and, only when true, `deterministic` (S6B B.2)."""
    assert port_kinds is not None
    result: dict[str, JsonValue] = {"port_kinds": dict(sorted(port_kinds.items()))}
    if deterministic:
        result["deterministic"] = True
    return result


def _read_port_kinds(value: object, path: str) -> dict[str, str]:
    return {
        name(key, join(path, key)): choice(item, join(path, key), PORT_KINDS)
        for key, item in mapping(value, path).items()
    }


def _read_deterministic(body: Mapping[str, JsonValue], path: str) -> bool:
    """`deterministic`: absent is false; it is written only when true."""
    if "deterministic" not in body:
        return False
    if body["deterministic"] is not True:
        raise DeclarationError(
            join(path, "deterministic"), "written only as true; omit it otherwise"
        )
    return True


def _launch(value: object, path: str) -> LockedLaunch:
    launch = members(
        value,
        path,
        required=(
            "launcher",
            "package_digest",
            "resources",
            "environment",
            "host",
        ),
        optional=("placement",),
    )
    resources = members(
        launch["resources"],
        join(path, "resources"),
        required=("cpu", "gpu"),
        optional=("memory_mib",),
    )
    environment = mapping(launch["environment"], join(path, "environment"))
    return LockedLaunch(
        launcher=name(launch["launcher"], join(path, "launcher")),
        package_digest=digest(launch["package_digest"], join(path, "package_digest")),
        cpu=integer(resources["cpu"], join(path, "resources", "cpu"), minimum=1),
        gpu=integer(resources["gpu"], join(path, "resources", "gpu"), minimum=0),
        memory_mib=integer(
            resources["memory_mib"], join(path, "resources", "memory_mib"), minimum=1
        )
        if "memory_mib" in resources
        else None,
        environment={
            key: text(item, join(join(path, "environment"), key))
            for key, item in environment.items()
        },
        placement=text(launch["placement"], join(path, "placement"))
        if "placement" in launch
        else None,
        host=read_host_command(launch["host"], join(path, "host")),
    )


def _locked_bindings(body: Mapping[str, JsonValue], path: str) -> dict[str, str]:
    bindings = read_network_bindings(
        body["network_bindings"], join(path, "network_bindings")
    )
    for bound_name, route in bindings.items():
        if route == "*" or route not in cast(list[str], body["network"]):
            raise DeclarationError(
                join(join(path, "network_bindings"), bound_name),
                "a binding must name a non-wildcard route listed in network",
            )
    return bindings


def _instance(value: object, path: str, timebase: int) -> LockedInstance:
    body = members(
        value,
        path,
        required=(
            "component",
            "category",
            "driving",
            "lookahead",
            "config",
            "input_acceptance",
            "run_ending",
            "retry",
            "watchdog",
            "launch",
            "credentials",
            "allow_insecure_credentials",
            "isolation",
            "network",
            "duration_source",
            "network_bindings",
            "data_bindings",
            "port_kinds",
        ),
        optional=("deterministic",),
    )
    acceptance = members(
        body["input_acceptance"],
        join(path, "input_acceptance"),
        required=("kind",),
        optional=("period",),
    )
    kind = choice(
        acceptance["kind"],
        join(path, "input_acceptance", "kind"),
        ("continuous", "sampled"),
    )
    if (kind == "sampled") != ("period" in acceptance):
        raise DeclarationError(
            join(path, "input_acceptance"), "exactly 'sampled' has a period"
        )
    period = (
        _locked(
            acceptance["period"], join(path, "input_acceptance", "period"), timebase
        )
        if "period" in acceptance
        else None
    )
    if period is not None and period.seconds <= 0:
        raise DeclarationError(
            join(path, "input_acceptance", "period"), "a sampling period is > 0"
        )
    watchdog = members(
        body["watchdog"], join(path, "watchdog"), required=WATCHDOG_CALLS
    )
    source = _duration_source(body["duration_source"], join(path, "duration_source"))
    return LockedInstance(
        component=_component(body["component"], join(path, "component")),
        category=choice(body["category"], join(path, "category"), CATEGORIES),
        driving=choice(body["driving"], join(path, "driving"), DRIVING),
        lookahead=_locked(body["lookahead"], join(path, "lookahead"), timebase),
        config=body["config"],
        sampled_period=period,
        run_ending=boolean(body["run_ending"], join(path, "run_ending")),
        retry=choice(body["retry"], join(path, "retry"), RETRIES),
        watchdog={
            key: None
            if item is None
            else integer(item, join(join(path, "watchdog"), key), minimum=1)
            for key, item in watchdog.items()
        },
        launch=_launch(body["launch"], join(path, "launch")),
        credentials=credential_grants(body["credentials"], join(path, "credentials")),
        allow_insecure_credentials=boolean(
            body["allow_insecure_credentials"], join(path, "allow_insecure_credentials")
        ),
        isolation=choice(body["isolation"], join(path, "isolation"), ISOLATION_LEVELS),
        network=read_routes(body["network"], join(path, "network")),
        network_bindings=_locked_bindings(body, path),
        data_bindings=_read_locked_data_bindings(
            body["data_bindings"], join(path, "data_bindings")
        ),
        duration_source=source.kind,
        concurrency_limit=source.concurrency_limit,
        port_kinds=_read_port_kinds(body["port_kinds"], join(path, "port_kinds")),
        deterministic=_read_deterministic(body, path),
    )


def _group_document(group: LockedDynamicGroup) -> dict[str, JsonValue]:
    return {
        "network_bindings": dict(sorted(group.network_bindings.items())),
        "data_bindings": {
            key: dict(value) for key, value in sorted(group.data_bindings.items())
        },
        "id": group.id,
        "component": _component_document(group.component),
        "connections": [_connection_document(item) for item in group.connections],
        "max_instances": group.max_instances,
        "managers": list(group.managers),
        "launch": _launch_document(group.launch),
        "credentials": dict(sorted(group.credentials.items())),
        "allow_insecure_credentials": group.allow_insecure_credentials,
        "isolation": group.isolation,
        "network": list(group.network),
        "watchdog": {key: group.watchdog[key] for key in WATCHDOG_CALLS},
        **_group_timing_document(group),
        "retry": group.retry,
    }


def _group_timing_document(group: LockedDynamicGroup) -> dict[str, JsonValue]:
    """The declarations that determine a group's scheduling."""
    assert group.lookahead is not None and group.duration_source is not None
    return {
        "lookahead": group.lookahead.to_document(),
        "duration_source": {"kind": group.duration_source},
        **_recorded_document(group.port_kinds, group.deterministic),
    }


def _group(value: object, path: str, timebase: int) -> LockedDynamicGroup:
    body = members(
        value,
        path,
        required=(
            "id",
            "component",
            "connections",
            "max_instances",
            "managers",
            "launch",
            "credentials",
            "allow_insecure_credentials",
            "isolation",
            "network",
            "watchdog",
            "network_bindings",
            "data_bindings",
            "lookahead",
            "duration_source",
            "port_kinds",
            "retry",
        ),
        optional=("deterministic",),
    )
    watchdog = members(
        body["watchdog"], join(path, "watchdog"), required=WATCHDOG_CALLS
    )
    group = LockedDynamicGroup(
        retry=choice(body["retry"], join(path, "retry"), RETRIES),
        id=name(body["id"], join(path, "id")),
        component=_component(body["component"], join(path, "component")),
        connections=tuple(
            _connection(item, join(join(path, "connections"), index))
            for index, item in enumerate(
                sequence(body["connections"], join(path, "connections"))
            )
        ),
        max_instances=integer(
            body["max_instances"], join(path, "max_instances"), minimum=1
        ),
        managers=names(body["managers"], join(path, "managers")),
        launch=_launch(body["launch"], join(path, "launch")),
        credentials=credential_grants(body["credentials"], join(path, "credentials")),
        allow_insecure_credentials=boolean(
            body["allow_insecure_credentials"], join(path, "allow_insecure_credentials")
        ),
        isolation=choice(body["isolation"], join(path, "isolation"), ISOLATION_LEVELS),
        network=read_routes(body["network"], join(path, "network")),
        network_bindings=_locked_bindings(body, path),
        data_bindings=_read_locked_data_bindings(
            body["data_bindings"], join(path, "data_bindings")
        ),
        watchdog={
            key: None
            if item is None
            else integer(item, join(join(path, "watchdog"), key), minimum=1)
            for key, item in watchdog.items()
        },
    )
    source = members(
        body["duration_source"], join(path, "duration_source"), required=("kind",)
    )
    return replace(
        group,
        lookahead=_locked(body["lookahead"], join(path, "lookahead"), timebase),
        duration_source=choice(
            source["kind"], join(path, "duration_source", "kind"), DURATION_SOURCES
        ),
        port_kinds=_read_port_kinds(body["port_kinds"], join(path, "port_kinds")),
        deterministic=_read_deterministic(body, path),
    )
