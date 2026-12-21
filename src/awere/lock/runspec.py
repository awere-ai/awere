"""The run spec: what an author writes to describe a run (spec S6 6.1-6.2).

A run spec selects components by path, digest or component name, instances with their
configuration, connections, groups of dynamic instances, run settings (`options`) and the
engineering settings of S6 6.5. `RunSpec.from_document` reads it strictly; the checks
that need manifests and schemas are planning's (`awere.lock.planning`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from typing import cast

from awere.base.canonical import INTEGER_MAX, JsonValue
from awere.base.duration import format_duration
from awere.base.lock.credentials import (
    CredentialIdentity,
    credential_grants,
    credential_id,
    credential_identities,
)
from awere.base.lock.defaults import DIRECTORY_BYTES, WATCHDOG_CALLS
from awere.base.lock.manifest import (
    DATA_NAME,
    DURATION_SOURCES,
    RETRIES,
)
from awere.base.lock.reading import (
    DeclarationError,
    boolean,
    choice,
    digest,
    duration,
    endpoint,
    integer,
    join,
    mapping,
    members,
    name,
    names,
    read_extensions,
    read_format,
    read_resources,
    sequence,
    text,
    unique,
)
from awere.base.lock.selectors import (
    RELEASE_VERSION_PATTERN,
    ComponentName,
    data_name,
    installed_component_name,
)
from awere.base.pointer import PointerError, tokens
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.run_ids import is_run_id
from awere.base.versions import RUN_SPEC_FORMAT, RUN_SPEC_FORMAT_VERSION

FAILURE_PRESETS = ("hold", "unattended", "strict")
EAGER_POLICIES = ("never", "threshold", "adaptive")
ISOLATION_LEVELS = ("debug", "L1", "L2", "L3", "L4")
"""The values of `isolation` (S9 9.4); `debug` is a value and not a level."""
RESERVED_SENDER = "awere"
INSTANCE = "instance"
"""The endpoint prefix of a dynamic instance in a group's connections."""


@dataclass(frozen=True, slots=True)
class ComponentRef:
    """An authored path, package digest or installed component selector."""

    path: str | None = None
    digest: str | None = None

    named: ComponentName | None = None

    def __post_init__(self) -> None:
        if (
            sum(value is not None for value in (self.path, self.digest, self.named))
            != 1
        ):
            raise ValueError(
                "a component reference has one of path, digest, or component name"
            )

    def __str__(self) -> str:
        if self.named is not None:
            return f"component {self.named.name}"
        return f"path {self.path}" if self.path is not None else f"digest {self.digest}"

    def document(self, key: str) -> JsonValue:
        """Write the authored value for a component key."""
        if self.named is not None:
            if "." in key:
                assert self.named.version is not None
                return self.named.version
            return self.named.document()
        if self.path is not None:
            return {"path": self.path}
        return {"digest": self.digest}


@dataclass(frozen=True, slots=True)
class Endpoint:
    """One end of a connection: an instance (or `instance`) and a port."""

    instance: str
    port: str

    def __str__(self) -> str:
        return f"{self.instance}.{self.port}"


@dataclass(frozen=True, slots=True)
class Connection:
    source: Endpoint
    target: Endpoint


@dataclass(frozen=True, slots=True)
class Launch:
    """The launch spec of an instance (S5 5.2.1); the package digest is added by planning."""

    launcher: str
    cpu: int = 1
    gpu: int = 0
    memory_mib: int | None = None
    environment: Mapping[str, str] = field(default_factory=dict)
    placement: str | None = None


@dataclass(frozen=True, slots=True)
class DurationSourceSpec:
    """The `duration_source` variant of an instance: declared, or measured with a limit (S6A A.3)."""

    kind: str
    concurrency_limit: int | None = None


@dataclass(frozen=True, slots=True)
class InstanceSpec:
    component: str
    config: JsonValue = field(default_factory=dict)
    launch: Launch = field(default_factory=lambda: Launch("local"))
    sampled_period: Fraction | None = None
    """None is `continuous`; a period p > 0 is `sampled(p)`."""
    run_ending: bool = False
    retry: str | None = None
    watchdog: Mapping[str, int | None] = field(default_factory=dict)
    credentials: Mapping[str, str] = field(default_factory=dict)
    allow_insecure_credentials: bool = False
    duration_source: DurationSourceSpec | None = None
    isolation: str | None = None
    """Overrides `options.isolation` for this instance."""
    network: tuple[str, ...] = ()
    """The routes this instance lists."""
    network_bindings: Mapping[str, str] = field(default_factory=dict)
    data_bindings: Mapping[str, Mapping[str, JsonValue]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DynamicGroupSpec:
    id: str
    component: str
    connections: tuple[Connection, ...]
    max_instances: int
    managers: tuple[str, ...]
    launch: Launch = field(default_factory=lambda: Launch("local"))
    """How dynamic instances are launched; the local launcher by default."""
    credentials: Mapping[str, str] = field(default_factory=dict)
    allow_insecure_credentials: bool = False
    isolation: str | None = None
    """Overrides `options.isolation` for every dynamic instance of the group."""
    network: tuple[str, ...] = ()
    """The routes that every dynamic instance of the group lists."""
    network_bindings: Mapping[str, str] = field(default_factory=dict)
    data_bindings: Mapping[str, Mapping[str, JsonValue]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ClockSpec:
    """The `clock` variant: logical, or real time with an optional pacing."""

    kind: str = "logical"
    pacing: Fraction | None = None


@dataclass(frozen=True, slots=True)
class EndSpec:
    """The end conditions (S4 4.12.1)."""

    logical_end: Fraction | None = None
    max_messages_total: int | None = None
    max_messages_per_instance: int | None = None
    max_microsteps_per_instant: int | None = None


@dataclass(frozen=True, slots=True)
class OrderVariant:
    """`seeded_shuffle` or `priority(senders)` (S4 4.7.2)."""

    kind: str
    priority: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OrderSpec:
    """`same_instant_order`: a default variant and receiver overrides."""

    default: OrderVariant = OrderVariant("seeded_shuffle")
    receivers: Mapping[str, OrderVariant] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class InjectionSpec:
    """A planned injection from `awere` (S6A A.3 Options, S10 10.9)."""

    at: Fraction
    instance: str
    port: str
    value: JsonValue


@dataclass(frozen=True, slots=True)
class OptionsSpec:
    """The run settings of S6A A.3 Options; None means "use the default"."""

    timebase: int | None = None
    clock: ClockSpec = ClockSpec()
    failure_preset: str | None = None
    end: EndSpec = EndSpec()
    seed: int | None = None
    same_instant_order: OrderSpec | None = None
    checkpoints: tuple[Fraction, ...] = ()
    injections: tuple[InjectionSpec, ...] = ()
    watchdog: Mapping[str, int | None] = field(default_factory=dict)
    recording_messages: str = "full"
    durability: str = "consistent_prefix"
    isolation: str = "debug"
    """The level of every instance and group; required in a document, with no default."""
    snapshot_directory_bytes: int = DIRECTORY_BYTES
    """The most that one capture of an instance's snapshot directories keeps."""


@dataclass(frozen=True, slots=True)
class EagerAdvance:
    """The eager-advance policy (S4 4.13); `delta_min` is for `threshold`."""

    policy: str = "never"
    delta_min: Fraction | None = None

    def to_document(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {"policy": self.policy}
        if self.delta_min is not None:
            result["delta_min"] = format_duration(self.delta_min)
        return result


@dataclass(frozen=True, slots=True)
class EngineeringSettings:
    """Settings that do not change the trajectory and are not locked (S6 6.5).

    The run spec may set eager advance and worker count. Each attempt journals
    the settings it used. `workers` is None when the framework chooses at run time.
    """

    eager_advance: EagerAdvance = EagerAdvance()
    workers: int | None = None

    def to_document(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {
            "eager_advance": self.eager_advance.to_document()
        }
        if self.workers is not None:
            result["workers"] = self.workers
        return result


@dataclass(frozen=True, slots=True)
class RunSpec:
    components: Mapping[str, ComponentRef]
    instances: Mapping[str, InstanceSpec]
    credential_identities: Mapping[str, CredentialIdentity] = field(
        default_factory=dict
    )
    connections: tuple[Connection, ...] = ()
    dynamic_instances: tuple[DynamicGroupSpec, ...] = ()
    options: OptionsSpec = OptionsSpec()
    engineering: EngineeringSettings = EngineeringSettings()
    metadata: Mapping[str, JsonValue] = field(default_factory=dict)
    annotations: Mapping[str, JsonValue] = field(default_factory=dict)
    network: Mapping[str, JsonValue] = field(default_factory=dict)
    """Selected network packages and routes (S6A, Network)."""

    version: int = field(default=RUN_SPEC_FORMAT_VERSION, repr=False, compare=False)

    @classmethod
    def from_document(cls, document: JsonValue) -> RunSpec:
        """Read a run spec document strictly.

        Raises:
            DeclarationError: The document is not a run spec of this version.
        """
        body = members(
            read_format(document, "", RUN_SPEC_FORMAT, RUN_SPEC_FORMAT_VERSION),
            "",
            required=("format", "version", "components", "instances", "options"),
            optional=(
                "credential_identities",
                "connections",
                "dynamic_instances",
                "network",
                "engineering",
                "metadata",
                "annotations",
            ),
        )
        components = {
            key: _component_ref(key, ref)
            for key, ref in mapping(body["components"], "/components").items()
        }
        instances = {
            _instance_name(key, join("/instances", key)): _instance(
                value, join("/instances", key), components
            )
            for key, value in mapping(body["instances"], "/instances").items()
        }
        credentials = credential_identities(
            body.get("credential_identities", {}), "/credential_identities"
        )
        connections = tuple(
            _connection(item, join("/connections", index))
            for index, item in enumerate(
                sequence(body.get("connections", []), "/connections")
            )
        )
        unique(connections, "/connections", "connections")
        for index, connection in enumerate(connections):
            for end in (connection.source, connection.target):
                if end.instance not in instances:
                    raise DeclarationError(
                        join("/connections", index), f"no instance {end.instance!r}"
                    )
        dynamic_instances = tuple(
            _group(
                item,
                join("/dynamic_instances", index),
                components,
                instances,
            )
            for index, item in enumerate(
                sequence(body.get("dynamic_instances", []), "/dynamic_instances")
            )
        )
        unique([p.id for p in dynamic_instances], "/dynamic_instances", "group ids")
        options = _options(body["options"], "/options")
        network = (
            read_network(
                body["network"],
                "/network",
                locked=False,
            )
            if "network" in body
            else {}
        )
        _required_route_members(
            network,
            {key for i in instances.values() for key in i.network}
            | {key for group in dynamic_instances for key in group.network},
            "/network",
        )
        engineering = _engineering(body.get("engineering", {}), "/engineering")
        metadata, annotations = read_extensions(body, "")
        return cls(
            credential_identities=credentials,
            components=components,
            instances=instances,
            connections=connections,
            dynamic_instances=dynamic_instances,
            options=options,
            network=network,
            engineering=engineering,
            metadata=metadata,
            annotations=annotations,
            version=cast(int, body["version"]),
        )


def _instance_name(value: str, path: str) -> str:
    name(value, path)
    if value in (RESERVED_SENDER, INSTANCE):
        raise DeclarationError(path, f"the instance name {value!r} is reserved")
    return value


def _path(value: object, where: str) -> str:
    path = text(value, where)
    if "\x00" in path:
        raise DeclarationError(where, "a path cannot contain NUL")
    return path


def _component_ref(key: str, value: object) -> ComponentRef:
    path = join("/components", key)
    if "." in key:
        installed_component_name(key, path)
        if (
            not isinstance(value, str)
            or RELEASE_VERSION_PATTERN.fullmatch(value) is None
        ):
            raise DeclarationError(
                path, f'write "{key}": "0.1.0" with an exact version'
            )
        return ComponentRef(named=ComponentName(key, value))
    name(key, path)
    if not isinstance(value, dict) or value.keys() not in (
        {"path"},
        {"digest"},
        {"component"},
        {"component", "version"},
    ):
        raise DeclarationError(
            path,
            'write {"path": "DIR"}, {"digest": "DIGEST"}, or '
            '{"component": "release.name", "version": "0.1.0"} (version optional)',
        )
    if "component" in value:
        return ComponentRef(named=ComponentName.read(value, path))
    if "path" in value:
        return ComponentRef(path=_path(value["path"], join(path, "path")))
    return ComponentRef(digest=digest(value["digest"], join(path, "digest")))


def _watchdog(value: object, path: str) -> dict[str, int | None]:
    body = members(value, path, optional=WATCHDOG_CALLS)
    result: dict[str, int | None] = {}
    for key, item in body.items():
        result[key] = (
            None if item is None else integer(item, join(path, key), minimum=1)
        )
    return result


def _isolation(body: Mapping[str, object], path: str) -> str | None:
    if "isolation" not in body:
        return None
    return choice(body["isolation"], join(path, "isolation"), ISOLATION_LEVELS)


ROUTE_MEMBERS = (
    "base",
    "cache",
    "credentials",
    "data_policy",
    "duration_source",
    "limits",
    "match_ignore",
    "max_body",
    "methods",
    "paths",
    "port",
    "private",
    "query",
    "request_headers",
    "response_headers",
    "scheme",
    "side_effects",
    "substitutions",
    "timeout",
)
"""The members of a route besides `target` (S6A)."""
MAX_BODY = 64 << 20
"""A route's `max_body` when it states none: 64 MiB (S9 9.6.2 item 11)."""


def read_network_bindings(value: object, path: str) -> dict[str, str]:
    """Bound names mapped to route keys (S6A)."""
    return {
        name(key, join(path, key)): text(route, join(path, key))
        for key, route in mapping(value, path).items()
    }


def read_network(
    value: object, path: str, *, locked: bool = True
) -> dict[str, JsonValue]:
    """The `network` member of a run spec or lock, as written: its packages and routes
    with the members of S6A. Planning checks what the members say (S9 9.6.2, 9.8)."""
    body = members(value, path, optional=("packages", "routes"))
    for key, item in mapping(body.get("packages", {}), join(path, "packages")).items():
        where = join(join(path, "packages"), key)
        name(key, where)
        package = members(
            item, where, required=("package",), optional=("network", "names")
        )
        digest(package["package"], join(where, "package"))
        for member in ("network", "names"):
            field_path = join(where, member)
            for index, entry in enumerate(
                sequence(package.get(member, []), field_path)
            ):
                text(entry, join(field_path, index))
    for key, item in mapping(body.get("routes", {}), join(path, "routes")).items():
        where = join(join(path, "routes"), key)
        route = members(
            item,
            where,
            required=("target",),
            optional=(
                *ROUTE_MEMBERS,
                "pin",
                *(("recording",) if locked else ()),
            ),
        )
        _route_members(route, where, locked=locked)
        if "pin" in route:
            pin_path = join(where, "pin")
            pin = members(route["pin"], pin_path, required=("address", "port"))
            text(pin["address"], join(pin_path, "address"))
            integer(pin["port"], join(pin_path, "port"), minimum=1, maximum=65535)
        if "max_body" in route:
            size = integer(route["max_body"], join(where, "max_body"), minimum=1)
            if size > MAX_BODY:
                raise Refused(
                    Refusal(
                        "route_max_body_invalid",
                        f"reading the body limit of route {key}",
                        f"max_body exceeds the transport maximum of {MAX_BODY} bytes",
                        f"set max_body to at most {MAX_BODY}",
                        RefusalClass.VALIDITY,
                        join(where, "max_body"),
                    )
                )
        if "substitutions" in route:
            rules = join(where, "substitutions")
            for index, rule in enumerate(sequence(route["substitutions"], rules)):
                _substitution(rule, join(rules, index))
    return body


def _route_texts(value: object, path: str) -> None:
    for index, item in enumerate(sequence(value, path)):
        text(item, join(path, index))


def _route_members(route: Mapping[str, JsonValue], path: str, *, locked: bool) -> None:
    """The types and closed values of Route and its nested schema types (S6A)."""
    target = route["target"]
    target_path = join(path, "target")
    if isinstance(target, dict):
        body = members(target, target_path, optional=("package", "recording"))
        if len(body) != 1:
            raise DeclarationError(
                target_path, "a target selects one package or recording"
            )
        for kind, value in body.items():
            where = join(target_path, kind)
            if kind == "recording":
                _reply_selector(value, where, locked=locked, cache=False)
                for key in ("timeout", "limits", "side_effects"):
                    if key in route:
                        raise DeclarationError(
                            join(path, key), "a recording route serves only its list"
                        )
            else:
                text(value, where)
    else:
        choice(target, target_path, ("real", "deny"))
    for kind in ("recording", "cache"):
        if kind in route:
            if target != "real" or {"recording", "cache"} <= route.keys():
                raise DeclarationError(
                    join(path, kind), "a real route selects at most one reply list"
                )
            _reply_selector(route[kind], join(path, kind), locked=locked, cache=True)
    if "scheme" in route:
        choice(route["scheme"], join(path, "scheme"), ("http", "https"))
    for member in ("side_effects", "private"):
        if member in route:
            boolean(route[member], join(path, member))
    if "port" in route:
        integer(route["port"], join(path, "port"), minimum=1, maximum=65535)
    if "base" in route:
        where = join(path, "base")
        base = members(route["base"], where, required=("port",))
        integer(base["port"], join(where, "port"), minimum=1024, maximum=65535)
    if "timeout" in route:
        duration(route["timeout"], join(path, "timeout"))
    if "limits" in route:
        where = join(path, "limits")
        limits = members(route["limits"], where, required=("requests", "bytes"))
        for member, value in limits.items():
            if value != "none":
                integer(value, join(where, member), minimum=0)
    if "duration_source" in route:
        _route_duration(route["duration_source"], join(path, "duration_source"))
    for member in ("methods", "paths", "query", "request_headers", "response_headers"):
        if member in route:
            _route_texts(route[member], join(path, member))
    if "credentials" in route:
        where = join(path, "credentials")
        for index, value in enumerate(sequence(route["credentials"], where)):
            credential_id(value, join(where, index))
    if "data_policy" in route:
        text(route["data_policy"], join(path, "data_policy"))
    if "match_ignore" in route:
        where = join(path, "match_ignore")
        ignored = members(route["match_ignore"], where, optional=("headers", "fields"))
        for member, value in ignored.items():
            _route_texts(value, join(where, member))
        for index, item in enumerate(cast(list[str], ignored.get("fields", []))):
            _body_pointer(item, join(join(where, "fields"), index))


def _reply_selector(value: object, path: str, *, locked: bool, cache: bool) -> None:
    selected = members(
        value,
        path,
        required=("run", "route", "list") if locked else ("run",),
        optional=("created",) if locked else () if cache else ("route",),
    )
    run_path = join(path, "run")
    run = text(selected["run"], run_path)
    if not locked and not is_run_id(run):
        raise _ReplyRunIdError(run_path, "expected a full run id")
    if "route" in selected:
        text(selected["route"], join(path, "route"))
    if selected.get("created") is not None:
        integer(selected["created"], join(path, "created"), minimum=0)
    if locked:
        at = join(path, "list")
        ref = members(selected["list"], at, required=("digest", "size", "media_type"))
        digest(ref["digest"], join(at, "digest"))
        integer(ref["size"], join(at, "size"), minimum=2)
        choice(
            ref["media_type"],
            join(at, "media_type"),
            ("application/vnd.awere.recording-list+json",),
        )


class _ReplyRunIdError(DeclarationError):
    fix = "copy the full run id from `awere list runs`"


def _body_pointer(value: str, path: str) -> None:
    """A pointer into a JSON body by RFC 6901, beginning with `/`, every `~` followed by
    `0` or `1`: a `match_ignore.fields` item or a substitution's `field` (S6A A.3 Network)."""
    try:
        tokens(value)
    except PointerError:
        raise DeclarationError(
            path, "expected a JSON pointer such as '/name' (RFC 6901)"
        ) from None


def _route_duration(value: object, path: str) -> None:
    body = mapping(value, path)
    kind = choice(body.get("kind"), join(path, "kind"), ("declared", "measured"))
    members(
        body,
        path,
        required=("kind",),
        optional=("duration", "from", "model") if kind == "declared" else (),
    )
    if "duration" in body:
        duration(body["duration"], join(path, "duration"))
    if "from" in body and not isinstance(body["from"], str):
        raise DeclarationError(join(path, "from"), "expected text")
    if "model" in body:
        where = join(path, "model")
        model = members(
            body["model"], where, required=("package",), optional=("parameters",)
        )
        text(model["package"], join(where, "package"))
        if "parameters" in model:
            mapping(model["parameters"], join(where, "parameters"))


def _substitution(value: object, path: str) -> None:
    """A rule by value, `{value, placeholder, request?}`, or by field, `{field,
    derived}`; a rule by field without `derived` is planning's (`field_rule_not_derived`,
    S9 9.8)."""
    rule = members(
        value, path, optional=("value", "placeholder", "request", "field", "derived")
    )
    if "value" in rule:
        credential_id(rule["value"], join(path, "value"))
    for member in ("placeholder", "field"):
        if member in rule:
            text(rule[member], join(path, member))
    if "request" in rule:
        sequence(rule["request"], join(path, "request"))
    if "derived" in rule:
        where = join(path, "derived")
        derived = members(rule["derived"], where, required=("key", "prefix"))
        credential_id(derived["key"], join(where, "key"))
        if not isinstance(derived["prefix"], str):
            raise DeclarationError(join(where, "prefix"), "expected text")
    if ("value" in rule) == ("field" in rule):
        raise DeclarationError(path, "a substitution selects by value or by field")
    if "value" in rule and ("derived" in rule or "placeholder" not in rule):
        raise DeclarationError(
            join(path, "placeholder"), "a rule by value has a fixed placeholder"
        )
    if "field" in rule and "request" in rule:
        raise DeclarationError(
            join(path, "request"), "a rule by field is one way and has no request"
        )
    if "field" in rule:  # S9 9.8: a pointer into the JSON body, `*` for every index
        _body_pointer(cast(str, rule["field"]), join(path, "field"))


def route_target(route: Mapping[str, JsonValue]) -> str:
    """The kind of a route's target: `real`, `deny`, `package`, `recording`, or `""`
    for a target of no such form."""
    target = route.get("target")
    if target in ("real", "deny"):
        return cast(str, target)
    if isinstance(target, dict) and len(target) == 1:
        (kind,) = target
        if kind in ("package", "recording"):
            return kind
    return ""


def _required_route_members(
    network: Mapping[str, JsonValue], listed: set[str], path: str
) -> None:
    """The members that S9 9.6.2 item 5 requires by target: `duration_source` but on
    `deny` and on a route that only packages list, `timeout` and `limits` on `real` and
    package targets, and `side_effects` on real targets."""
    routes = cast(Mapping[str, Mapping[str, JsonValue]], network.get("routes", {}))
    packages = cast(Mapping[str, Mapping[str, JsonValue]], network.get("packages", {}))
    by_packages: set[str] = set()
    for package in packages.values():
        listed_by = package.get("network")
        if isinstance(listed_by, list):
            by_packages.update(key for key in listed_by if isinstance(key, str))
    for key, route in sorted(routes.items()):
        where = join(join(path, "routes"), key)
        target = route_target(route)
        if target == "":
            raise DeclarationError(
                join(where, "target"),
                "a target is real, deny, {package: KEY} or {recording: {run: RUN}}",
            )
        required = []
        if target != "deny" and (key in listed or key not in by_packages):
            required.append("duration_source")
        if target in ("real", "package"):
            required += ["timeout", "limits"]
        if target == "real":
            required.append("side_effects")
        for member in sorted(required):
            if member not in route:
                raise DeclarationError(join(where, member), "missing required member")


def read_routes(value: object, path: str) -> tuple[str, ...]:
    """The distinct routes that an instance or group lists, sorted."""
    routes = tuple(
        text(item, join(path, index))
        for index, item in enumerate(sequence(value, path))
    )
    unique(routes, path, "routes")
    return tuple(sorted(routes))


def _read_authored_data_bindings(
    value: object, path: str
) -> dict[str, Mapping[str, JsonValue]]:
    found: dict[str, Mapping[str, JsonValue]] = {}
    for key, item in sorted(mapping(value, path).items()):
        where = join(path, key)
        if not DATA_NAME.fullmatch(key):
            raise DeclarationError(where, "a data entry name is [a-z][a-z0-9-]*")
        source = members(
            item,
            where,
            optional=("digest", "path", "name"),
        )
        if "name" in source:
            if source.keys() != {"name"}:
                raise DeclarationError(
                    where, "a data name is the only member of its source"
                )
            data_name(source["name"], join(where, "name"))
        elif not source:
            raise DeclarationError(where, "a data source has a digest or a path")
        else:
            if "digest" in source:
                digest(source["digest"], join(where, "digest"))
            if "path" in source:
                _path(source["path"], join(where, "path"))
        found[key] = source
    return found


def _launch(value: object, path: str) -> Launch:
    body = members(
        value,
        path,
        required=("launcher",),
        optional=(
            "resources",
            "environment",
            "placement",
        ),
    )
    resources = read_resources(body.get("resources", {}), join(path, "resources"))
    environment: dict[str, str] = {}
    for key, item in mapping(
        body.get("environment", {}), join(path, "environment")
    ).items():
        if not isinstance(item, str):
            raise DeclarationError(
                join(join(path, "environment"), key), "expected text"
            )
        environment[key] = item
    return Launch(
        launcher=name(body["launcher"], join(path, "launcher")),
        cpu=resources.get("cpu", 1),
        gpu=resources.get("gpu", 0),
        memory_mib=resources.get("memory_mib"),
        environment=environment,
        placement=text(body["placement"], join(path, "placement"))
        if "placement" in body
        else None,
    )


def _duration_source(value: object, path: str) -> DurationSourceSpec:
    body = members(value, path, required=("kind",), optional=("concurrency_limit",))
    kind = choice(body["kind"], join(path, "kind"), DURATION_SOURCES)
    if "concurrency_limit" in body and kind != "measured":
        raise DeclarationError(
            join(path, "concurrency_limit"), "only a measured component has a limit"
        )
    return DurationSourceSpec(
        kind,
        integer(body["concurrency_limit"], join(path, "concurrency_limit"), minimum=1)
        if "concurrency_limit" in body
        else None,
    )


def _component_key(
    value: JsonValue, path: str, components: Mapping[str, ComponentRef]
) -> str:
    if not isinstance(value, str) or value not in components:
        raise DeclarationError(
            path,
            f"{value!r} must be a key in components. Use the full installed name "
            'for a version entry, for example "meeting.room", or a declared component label',
        )
    return value


def _instance(
    value: object, path: str, components: Mapping[str, ComponentRef]
) -> InstanceSpec:
    body = members(
        value,
        path,
        required=("component",),
        optional=(
            "config",
            "launch",
            "input_acceptance",
            "run_ending",
            "retry",
            "watchdog",
            "credentials",
            "allow_insecure_credentials",
            "isolation",
            "network",
            "network_bindings",
            "data_bindings",
            "duration_source",
        ),
    )
    period = None
    if "input_acceptance" in body:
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
        if kind == "sampled":
            period = duration(
                acceptance["period"], join(path, "input_acceptance", "period")
            )
            if period <= 0:
                raise DeclarationError(
                    join(path, "input_acceptance", "period"), "a sampling period is > 0"
                )
    return InstanceSpec(
        component=_component_key(
            body["component"], join(path, "component"), components
        ),
        config=body.get("config", {}),
        launch=_launch(body["launch"], join(path, "launch"))
        if "launch" in body
        else Launch("local"),
        sampled_period=period,
        run_ending=boolean(body.get("run_ending", False), join(path, "run_ending")),
        retry=choice(body["retry"], join(path, "retry"), RETRIES)
        if "retry" in body
        else None,
        watchdog=_watchdog(body.get("watchdog", {}), join(path, "watchdog")),
        credentials=credential_grants(
            body.get("credentials", {}), join(path, "credentials")
        ),
        allow_insecure_credentials=boolean(
            body.get("allow_insecure_credentials", False),
            join(path, "allow_insecure_credentials"),
        ),
        isolation=_isolation(body, path),
        network=read_routes(body.get("network", []), join(path, "network")),
        data_bindings=_read_authored_data_bindings(
            body.get("data_bindings", {}), join(path, "data_bindings")
        ),
        network_bindings=read_network_bindings(
            body.get("network_bindings", {}), join(path, "network_bindings")
        ),
        duration_source=_duration_source(
            body["duration_source"], join(path, "duration_source")
        )
        if "duration_source" in body
        else None,
    )


def _connection(value: object, path: str) -> Connection:
    body = members(value, path, required=("from", "to"))
    source = Endpoint(*endpoint(body["from"], join(path, "from")))
    target = Endpoint(*endpoint(body["to"], join(path, "to")))
    return Connection(source, target)


def _group(
    value: object,
    path: str,
    components: Mapping[str, ComponentRef],
    instances: Mapping[str, InstanceSpec],
) -> DynamicGroupSpec:
    body = members(
        value,
        path,
        required=("id", "component", "connections", "max_instances", "managers"),
        optional=(
            "launch",
            "credentials",
            "allow_insecure_credentials",
            "isolation",
            "network",
            "network_bindings",
            "data_bindings",
        ),
    )
    component = _component_key(body["component"], join(path, "component"), components)
    connections = tuple(
        _connection(item, join(join(path, "connections"), index))
        for index, item in enumerate(
            sequence(body["connections"], join(path, "connections"))
        )
    )
    for index, connection in enumerate(connections):
        where = join(join(path, "connections"), index)
        sides = [connection.source.instance, connection.target.instance]
        if sides.count(INSTANCE) != 1:
            raise DeclarationError(
                where, "exactly one end of a group connection is 'instance'"
            )
        other = sides[1] if sides[0] == INSTANCE else sides[0]
        if other not in instances:
            raise DeclarationError(where, f"no instance {other!r}")
    unique(connections, join(path, "connections"), "connections")
    return DynamicGroupSpec(
        id=name(body["id"], join(path, "id")),
        component=component,
        connections=connections,
        max_instances=integer(body["max_instances"], join(path, "max_instances")),
        managers=names(body["managers"], join(path, "managers")),
        launch=_launch(body["launch"], join(path, "launch"))
        if "launch" in body
        else Launch("local"),
        credentials=credential_grants(
            body.get("credentials", {}), join(path, "credentials")
        ),
        allow_insecure_credentials=boolean(
            body.get("allow_insecure_credentials", False),
            join(path, "allow_insecure_credentials"),
        ),
        isolation=_isolation(body, path),
        network=read_routes(body.get("network", []), join(path, "network")),
        data_bindings=_read_authored_data_bindings(
            body.get("data_bindings", {}), join(path, "data_bindings")
        ),
        network_bindings=read_network_bindings(
            body.get("network_bindings", {}), join(path, "network_bindings")
        ),
    )


def _clock(value: object, path: str) -> ClockSpec:
    body = members(value, path, required=("kind",), optional=("pacing",))
    kind = choice(body["kind"], join(path, "kind"), ("logical", "real_time"))
    if "pacing" in body and kind != "real_time":
        raise DeclarationError(
            join(path, "pacing"), "only a real_time clock has pacing"
        )
    pacing = None
    if "pacing" in body:
        pacing = duration(body["pacing"], join(path, "pacing"))
        if pacing <= 0:
            raise DeclarationError(join(path, "pacing"), "the pacing interval is > 0")
    return ClockSpec(kind, pacing)


def _end(value: object, path: str) -> EndSpec:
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
    where = join(path, "max_messages")
    return EndSpec(
        logical_end=duration(body["logical_end"], join(path, "logical_end"))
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


def order_variant(value: object, path: str) -> OrderVariant:
    """Read one same-instant order variant (`seeded_shuffle` or `priority`)."""
    body = members(value, path, required=("kind",), optional=("senders",))
    kind = choice(body["kind"], join(path, "kind"), ("seeded_shuffle", "priority"))
    if (kind == "priority") != ("senders" in body):
        raise DeclarationError(path, "exactly 'priority' has a list")
    if kind == "priority":
        return OrderVariant(
            kind, names(body["senders"], join(path, "senders"), ordered=True)
        )
    return OrderVariant(kind)


def _order(value: object, path: str) -> OrderSpec:
    body = members(value, path, optional=("default", "receivers"))
    receivers = {
        name(key, join(join(path, "receivers"), key)): order_variant(
            item, join(join(path, "receivers"), key)
        )
        for key, item in mapping(
            body.get("receivers", {}), join(path, "receivers")
        ).items()
    }
    return OrderSpec(
        default=order_variant(body["default"], join(path, "default"))
        if "default" in body
        else OrderVariant("seeded_shuffle"),
        receivers=receivers,
    )


def _injection(value: object, path: str) -> InjectionSpec:
    body = members(value, path, required=("at", "instance", "port", "value"))
    return InjectionSpec(
        at=duration(body["at"], join(path, "at")),
        instance=name(body["instance"], join(path, "instance")),
        port=name(body["port"], join(path, "port")),
        value=body["value"],
    )


def _checkpoint_times(value: object, path: str) -> tuple[Fraction, ...]:
    checkpoints = tuple(
        duration(item, join(path, index))
        for index, item in enumerate(sequence(value, path))
    )
    unique(checkpoints, path, "checkpoint times")
    return tuple(sorted(checkpoints))


def _recording_messages(value: object, path: str) -> str:
    recording = members(value, path, optional=("messages",))
    return choice(
        recording.get("messages", "full"), join(path, "messages"), ("full", "digest")
    )


def _options(value: object, path: str) -> OptionsSpec:
    body = members(
        value,
        path,
        required=("isolation",),
        optional=(
            "timebase",
            "clock",
            "failure_preset",
            "end",
            "seed",
            "same_instant_order",
            "checkpoints",
            "injections",
            "watchdog",
            "recording",
            "durability",
            "snapshot_directory_bytes",
        ),
    )
    return OptionsSpec(
        timebase=integer(body["timebase"], join(path, "timebase"), minimum=1)
        if "timebase" in body
        else None,
        clock=_clock(body["clock"], join(path, "clock"))
        if "clock" in body
        else ClockSpec(),
        failure_preset=choice(
            body["failure_preset"], join(path, "failure_preset"), FAILURE_PRESETS
        )
        if "failure_preset" in body
        else None,
        end=_end(body.get("end", {}), join(path, "end")),
        seed=integer(body["seed"], join(path, "seed"), minimum=0, maximum=INTEGER_MAX)
        if "seed" in body
        else None,
        same_instant_order=_order(
            body["same_instant_order"], join(path, "same_instant_order")
        )
        if "same_instant_order" in body
        else None,
        checkpoints=_checkpoint_times(
            body.get("checkpoints", []), join(path, "checkpoints")
        ),
        injections=tuple(
            _injection(item, join(join(path, "injections"), index))
            for index, item in enumerate(
                sequence(body.get("injections", []), join(path, "injections"))
            )
        ),
        watchdog=_watchdog(body.get("watchdog", {}), join(path, "watchdog")),
        recording_messages=_recording_messages(
            body.get("recording", {}),
            join(path, "recording"),
        ),
        durability=choice(
            body.get("durability", "consistent_prefix"),
            join(path, "durability"),
            ("consistent_prefix", "strict"),
        ),
        snapshot_directory_bytes=integer(
            body.get("snapshot_directory_bytes", DIRECTORY_BYTES),
            join(path, "snapshot_directory_bytes"),
            minimum=1,
        ),
        isolation=choice(body["isolation"], join(path, "isolation"), ISOLATION_LEVELS),
    )


def _engineering(value: object, path: str) -> EngineeringSettings:
    body = members(
        value,
        path,
        optional=("eager_advance", "workers"),
    )
    eager = members(
        body.get("eager_advance", {"policy": "never"}),
        join(path, "eager_advance"),
        required=("policy",),
        optional=("delta_min",),
    )
    policy = choice(
        eager["policy"], join(path, "eager_advance", "policy"), EAGER_POLICIES
    )
    if (policy == "threshold") != ("delta_min" in eager):
        raise DeclarationError(
            join(path, "eager_advance"), "exactly 'threshold' has delta_min"
        )
    return EngineeringSettings(
        eager_advance=EagerAdvance(
            policy,
            duration(eager["delta_min"], join(path, "eager_advance", "delta_min"))
            if "delta_min" in eager
            else None,
        ),
        workers=integer(body["workers"], join(path, "workers"), minimum=1)
        if "workers" in body
        else None,
    )
