"""The route table of one attempt (spec S9 9.6.2, 9.6.3): what every mediator process
holds, made by `awere` from the lock. It holds no credential or substituted value.

A route has an index, which is how the processes name it to one another, its key, its
canonical authority, whether it is credentialed, its base port and its time. The grants
say which routes each source (an instance or a group's instance) lists. Every listener
of a source is a loopback port: the proxy's, which is fixed, and one per base route.

A route also holds its policy (S9 9.6.2 items 6, 7 and 11): its lists, `max_body`,
`limits`, its credential identities and substitutions; the table holds each `mediated`
identity's placeholder and scope, and each source's grant (position and identities) on
each credentialed route.

`address` pins where the broker connects instead of resolving the route's name. It comes from
the route's loopback `pin`, overridden by the test pins of the framework's tests and of
`component check`.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import cast

from awere.base.canonical import JsonValue, canonical_json_bytes
from awere.base.digest import sha256_text
from awere.base.duration import DurationError, parse_duration
from awere.base.hosts import canonical_host
from awere.base.launch.containment import PROXY_PORT
from awere.network.wire import MAX_BODY

DEFAULT_PORTS = {"https": 443, "http": 80}


type Position = tuple[str, str, str]
"""Where a credential or substituted value sits in a request: `("header", NAME,
PREFIX)` with NAME in lower case, `("query", NAME, "")` or `("body", POINTER, "")`."""


def position_of(value: object) -> Position:
    """The position of a manifest need or a substitution's `request` item.

    Raises:
        ValueError: not one of the three forms.
    """
    if isinstance(value, Mapping):
        keys = set(value)
        if keys == {"header", "prefix"} or keys == {"header"}:
            return (
                "header",
                str(value["header"]).lower(),
                str(value.get("prefix", "")),
            )
        if keys == {"query"}:
            return ("query", str(value["query"]), "")
        if keys == {"body"}:
            return ("body", str(value["body"]), "")
    raise ValueError(f"{value!r} is no position")


@dataclass(frozen=True, slots=True)
class Identity:
    """A credential identity of `use: "mediated"`: its placeholder and scope. The table
    never holds its value."""

    id: str
    placeholder: str
    scope_host: str
    scope_path: str = "/"

    def covers(self, host: str, path: str) -> bool:
        return host == self.scope_host and below(path, self.scope_path)

    def document(self) -> list[str]:
        return [self.id, self.placeholder, self.scope_host, self.scope_path]


def below(path: str, prefix: str) -> bool:
    """Whether `path` lies below `prefix` on a segment boundary: `/a` covers `/a` and
    `/a/b`, not `/ab`; `/a/` covers what lies under `/a/`."""
    if prefix in ("", "/") or path == prefix:
        return True
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path.startswith(prefix + "/")


@dataclass(frozen=True, slots=True)
class Substitution:
    """One substitution of a route: by value (`value`, the identity of the real value,
    with a fixed `placeholder` and its `request` positions) or by field (`field`, a
    pointer with `*` for an array index, and the `key` and `prefix` of its derived
    placeholder)."""

    value: str = ""
    placeholder: str = ""
    request: tuple[Position, ...] = ()
    field: str = ""
    key: str = ""
    prefix: str = ""

    def document(self) -> list[object]:
        return [
            self.value,
            self.placeholder,
            [list(p) for p in self.request],
            self.field,
            self.key,
            self.prefix,
        ]


MAX_COMPUTED_SECONDS = Fraction(86400)
"""The largest duration a package or a latency model may give (S4 4.5.7 item 3)."""
MAX_DURATION_TEXT = 64
"""The longest text of such a duration."""
MODEL_SECONDS = 30.0
"""How long a latency model may take to give a duration (S9 9.6.9), in all."""
DURATION_HEADER = "awere-duration"
"""The response header in which a package gives its reply's duration (S9 9.6.9)."""


COMPUTED_GRID = 10**9
"""A computed duration is a whole number of nanoseconds: its sums stay cheap."""


def computed_duration(text: str) -> Fraction | None:
    """A duration a package or a latency model gave, within its bounds; None when it is
    no S4 4.2 duration text of at most 64 characters, above one day, or not a whole
    number of nanoseconds (at most nine decimal places)."""
    if not isinstance(text, str) or len(text) > MAX_DURATION_TEXT:
        return None
    try:
        value = parse_duration(text)
    except DurationError:
        return None
    if value > MAX_COMPUTED_SECONDS or COMPUTED_GRID % value.denominator:
        return None
    return value


@dataclass(frozen=True, slots=True)
class Computed:
    """Where a route's `declared` durations come from when they are no constant (S4
    4.5.7 item 3): the reply of the package that is the route's target (`package`), or
    a latency model (`model`), a network package with a duration interface."""

    kind: str
    """`package` or `model`."""
    package: str = ""
    """The model's package key; empty for `package`."""
    port: int = 0
    path: str = ""
    parameters: str = "{}"
    """The model's parameters, its defaults with the route's overrides, as canonical
    JSON."""
    by: str = ""
    """The identity of the source, which a recorded duration carries: the digest of
    the package's digest, the kind and the parameters."""

    def document(self) -> list[object]:
        return [self.kind, self.package, self.port, self.path, self.parameters, self.by]


def computed_of(
    kind: str,
    package: str,
    digest: str,
    interface: tuple[int, str, Mapping[str, object]] | None = None,
    overrides: Mapping[str, object] | None = None,
) -> Computed:
    """The `Computed` of a route; `interface` is the model's port, path and defaults."""
    port, path, defaults = interface or (0, "", {})
    parameters = {**defaults, **(overrides or {})}
    text = canonical_json_bytes(cast(JsonValue, parameters)).decode()
    by = sha256_text(
        canonical_json_bytes(
            cast(JsonValue, {"package": digest, "kind": kind, "parameters": parameters})
        )
    )
    return Computed(kind, package if kind == "model" else "", port, path, text, by)


@dataclass(frozen=True, slots=True)
class Grant:
    """What one source holds on one credentialed route: the position of its need and the
    identities its needs on the route map to."""

    position: Position
    identities: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Route:
    index: int
    key: str
    scheme: str = "https"
    host: str = ""
    """The canonical host; empty for `*`, which takes the client's."""
    port: int = 443
    credentialed: bool = False
    base: int | None = None
    duration: Fraction | None = None
    """The declared duration D; None for a `measured` route (S4 4.5.6) and for a
    computed one."""
    computed: Computed | None = None
    """Where a `declared` route's computed durations come from (S4 4.5.7 item 3)."""
    timeout: Fraction | int | None = None
    address: tuple[str, int] | None = None
    target: str = "real"
    """`real`, `deny`, `package` or `recording`."""
    private: bool = False
    methods: tuple[str, ...] | None = None
    paths: tuple[str, ...] | None = None
    query: tuple[str, ...] | None = None
    request_headers: tuple[str, ...] | None = None
    response_headers: tuple[str, ...] | None = None
    """The route's lists; None for an absent list, which passes."""
    identities: tuple[str, ...] = ()
    substitutions: tuple[Substitution, ...] = ()
    max_body: int = MAX_BODY
    requests: int | None = None
    bytes: int | None = None
    """`limits`; None for `"none"`."""
    side_effects: bool = False
    """Whether a repeat of a request matters: then a complete upstream 5xx leaves the
    outcome unresolved too (S9 9.10.7)."""
    package: str = ""
    """A `package` target's key, and the declared port it reaches (S9 9.6.9)."""
    package_port: int = 0

    def timeout_seconds(self, default: float) -> float:
        """Convert to the platform's wall clock range only at the deadline."""
        if self.timeout is None:
            return default
        return float(min(self.timeout, threading.TIMEOUT_MAX - 1))

    @property
    def authority(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.port)

    @property
    def live(self) -> bool:
        """Whether a request on the route may go out to an upstream service."""
        return self.target == "real"

    def document(self) -> dict[str, object]:
        return {
            "index": self.index,
            "key": self.key,
            "scheme": self.scheme,
            "host": self.host,
            "port": self.port,
            "credentialed": self.credentialed,
            "base": self.base,
            "duration": None if self.duration is None else str(self.duration),
            "computed": None if self.computed is None else self.computed.document(),
            "timeout": None if self.timeout is None else str(self.timeout),
            "address": None if self.address is None else list(self.address),
            "target": self.target,
            "private": self.private,
            "lists": [
                None if items is None else list(items)
                for items in (
                    self.methods,
                    self.paths,
                    self.query,
                    self.request_headers,
                    self.response_headers,
                )
            ],
            "identities": list(self.identities),
            "substitutions": [item.document() for item in self.substitutions],
            "max_body": self.max_body,
            "limits": [self.requests, self.bytes],
            "side_effects": self.side_effects,
            "package": [self.package, self.package_port],
        }

    @classmethod
    def from_document(cls, value: Mapping[str, object]) -> Route:
        duration = value["duration"]
        computed = value.get("computed")
        address = value["address"]
        base = value["base"]
        timeout = value["timeout"]
        lists = value["lists"]
        limits = value["limits"]
        substitutions = value["substitutions"]
        assert isinstance(lists, list) and isinstance(limits, list)
        assert isinstance(substitutions, list)
        listed = [None if item is None else tuple(map(str, item)) for item in lists]
        return cls(
            index=int(str(value["index"])),
            key=str(value["key"]),
            scheme=str(value["scheme"]),
            host=str(value["host"]),
            port=int(str(value["port"])),
            credentialed=value["credentialed"] is True,
            base=None if base is None else int(str(base)),
            duration=None if duration is None else Fraction(str(duration)),
            computed=None
            if not isinstance(computed, list)
            else Computed(
                str(computed[0]),
                str(computed[1]),
                int(computed[2]),
                str(computed[3]),
                str(computed[4]),
                str(computed[5]),
            ),
            timeout=None if timeout is None else Fraction(str(timeout)),
            address=None
            if address is None
            else (str(address[0]), int(address[1]))  # type: ignore[index]
            if isinstance(address, list)
            else None,
            target=str(value["target"]),
            private=value["private"] is True,
            methods=listed[0],
            paths=listed[1],
            query=listed[2],
            request_headers=listed[3],
            response_headers=listed[4],
            identities=tuple(map(str, cast(list[object], value["identities"]))),
            substitutions=tuple(
                Substitution(
                    str(v),
                    str(p),
                    tuple(_position(item) for item in r),
                    str(f),
                    str(k),
                    str(x),
                )
                for v, p, r, f, k, x in substitutions
            ),
            max_body=int(str(value["max_body"])),
            requests=None if limits[0] is None else int(limits[0]),
            bytes=None if limits[1] is None else int(limits[1]),
            side_effects=value.get("side_effects") is True,
            package=str(cast(list[object], value["package"])[0]),
            package_port=int(str(cast(list[object], value["package"])[1])),
        )


def _position(item: object) -> Position:
    assert isinstance(item, list) and len(item) == 3
    return (str(item[0]), str(item[1]), str(item[2]))


@dataclass(frozen=True)
class RouteTable:
    routes: tuple[Route, ...]
    grants: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    identities: Mapping[str, Identity] = field(default_factory=dict)
    """The `mediated` identities of the routes, by id."""
    credentials: Mapping[str, Mapping[int, Grant]] = field(default_factory=dict)
    """What each source (as `grants`) holds on each credentialed route it lists."""
    packages: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    """The declared ports of each selected network package, by key (S9 9.6.9): a
    package is also a source when it lists routes."""

    def __post_init__(self) -> None:
        for position, route in enumerate(self.routes):
            if route.index != position:
                raise ValueError("a route's index is its place in the table")
        for source, granted in self.grants.items():
            if any(not 0 <= index < len(self.routes) for index in granted):
                raise ValueError(f"{source} is granted a route the table lacks")
        for source, held in self.credentials.items():
            for index, grant in held.items():
                if index not in self.grants.get(source, ()):
                    raise ValueError(f"{source} holds a credential off its routes")
                if any(i not in self.identities for i in grant.identities):
                    raise ValueError(f"{source} holds an identity the table lacks")

    def route(self, index: int) -> Route | None:
        return self.routes[index] if 0 <= index < len(self.routes) else None

    def key(self, source: str) -> str | None:
        """The instance or group whose routes `source` has; None without routes."""
        return self._key(source)

    def _key(self, source: str) -> str | None:
        if source in self.grants:
            return source
        group, _, number = source.rpartition("-")
        if group and number.isdigit() and group in self.grants:
            return group
        return None

    def grants_of(self, source: str) -> tuple[int, ...] | None:
        """The routes `source` lists: an instance's own, or for a dynamic instance
        `GROUP-N` its group's; None for a source without routes."""
        key = self._key(source)
        return None if key is None else self.grants[key]

    def granted(self, source: str, index: int) -> bool:
        return index in (self.grants_of(source) or ())

    def grant(self, source: str, index: int) -> Grant | None:
        """The credential grant of `source` on route `index`, if it holds one."""
        key = self._key(source)
        if key is None or not self.granted(source, index):
            return None
        return self.credentials.get(key, {}).get(index)

    def placeholders(self) -> dict[str, str]:
        """Every fixed placeholder of the table and what it stands for: an identity's
        id, or a substitution's value identity."""
        known = {i.placeholder: i.id for i in self.identities.values()}
        for route in self.routes:
            for rule in route.substitutions:
                if rule.placeholder:
                    known[rule.placeholder] = rule.value
        return known

    def named(self, host: str) -> Route | None:
        """The route whose key selects `host`: its own name or private address, else
        `*`; None when neither exists."""
        wildcard = None
        for route in self.routes:
            if route.key == "*":
                wildcard = route
            elif route.host == host:
                return route
        return wildcard

    def listeners(self, source: str) -> tuple[int, ...]:
        """The loopback ports of `source`: the proxy's, then each base route's."""
        granted = self.grants_of(source)
        if granted is None:
            return ()
        bases = sorted(
            {
                route.base
                for index in granted
                if (route := self.routes[index]).base is not None
            }
        )
        return (PROXY_PORT, *bases)

    def on_port(self, source: str, port: int) -> Route | None:
        """The base route of `source` on `port`; None for the proxy and other ports."""
        for index in self.grants_of(source) or ():
            if self.routes[index].base == port:
                return self.routes[index]
        return None

    @property
    def credentialed(self) -> bool:
        """Whether a credential process is needed: a live credentialed route."""
        return any(r.credentialed and r.live for r in self.routes)

    def terminates(self) -> bool:
        """Whether a client can send `CONNECT` to a route: TLS is terminated for it (S9
        9.7.6), so the attempt needs a certificate authority."""
        return any(r.scheme == "https" for r in self.routes)

    def resolves(self) -> bool:
        """Whether a live route has a name for the broker to resolve."""
        return any(r.live and not r.private and r.address is None for r in self.routes)

    def ports(self) -> tuple[int, ...]:
        """The TCP ports the broker may connect to: each live route's, each pin's, and
        53 for the resolvers when a live route has a name to resolve."""
        ports = {r.port for r in self.routes if r.live}
        if self.resolves():
            ports.add(53)
        ports |= {r.address[1] for r in self.routes if r.address is not None}
        ports |= {port for declared in self.packages.values() for port in declared}
        if any(r.key == "*" and r.live for r in self.routes):
            ports |= set(DEFAULT_PORTS.values())
        return tuple(sorted(ports))

    def document(self) -> dict[str, object]:
        return {
            "routes": [route.document() for route in self.routes],
            "grants": {source: list(g) for source, g in sorted(self.grants.items())},
            "identities": [i.document() for _, i in sorted(self.identities.items())],
            "credentials": {
                source: [
                    [index, list(grant.position), list(grant.identities)]
                    for index, grant in sorted(held.items())
                ]
                for source, held in sorted(self.credentials.items())
            },
            "packages": {key: list(p) for key, p in sorted(self.packages.items())},
        }

    @classmethod
    def from_document(cls, value: object) -> RouteTable:
        assert isinstance(value, Mapping)
        routes = value["routes"]
        grants = value["grants"]
        identities = value["identities"]
        credentials = value["credentials"]
        assert isinstance(routes, list) and isinstance(grants, dict)
        assert isinstance(identities, list) and isinstance(credentials, dict)
        return cls(
            tuple(Route.from_document(item) for item in routes),
            {
                str(source): tuple(int(i) for i in granted)
                for source, granted in grants.items()
            },
            {str(item[0]): Identity(*map(str, item)) for item in identities},
            {
                str(source): {
                    int(index): Grant(_position(position), tuple(map(str, held)))
                    for index, position, held in items
                }
                for source, items in credentials.items()
            },
            {
                str(key): tuple(int(port) for port in ports)
                for key, ports in cast(
                    Mapping[str, list[int]], value.get("packages", {})
                ).items()
            },
        )


def _list(
    body: Mapping[str, object], name: str, lower: bool = False
) -> tuple[str, ...] | None:
    value = body.get(name)
    if value is None:
        return None
    assert isinstance(value, list)
    return tuple(str(item).lower() if lower else str(item) for item in value)


def _limit(value: object) -> int | None:
    return None if value == "none" or value is None else int(str(value))


def _scope(identity: str, scope: object) -> tuple[str, str]:
    if not isinstance(scope, str) or not scope:
        raise ValueError(f"identity {identity}: the scope is a host and path prefix")
    host, slash, path = scope.partition("/")
    return canonical_host(host), "/" + path if slash else "/"


def _substitution(item: object) -> Substitution:
    assert isinstance(item, Mapping)
    derived = item.get("derived")
    request = item.get("request", [])
    assert isinstance(request, list)
    return Substitution(
        value=str(item.get("value", "")),
        placeholder=str(item.get("placeholder", "")),
        request=tuple(position_of(p) for p in request),
        field=str(item.get("field", "")),
        key=str(derived["key"]) if isinstance(derived, Mapping) else "",
        prefix=str(derived.get("prefix", "")) if isinstance(derived, Mapping) else "",
    )


def from_lock(
    network: Mapping[str, object],
    grants: Mapping[str, Sequence[str]],
    addresses: Mapping[str, tuple[str, int]] | None = None,
    *,
    identities: Mapping[str, Mapping[str, object]] | None = None,
    needs: Mapping[str, Mapping[str, tuple[object, Sequence[str]]]] | None = None,
    packages: Mapping[str, Sequence[int]] | None = None,
    models: Mapping[str, tuple[str, tuple[int, str, Mapping[str, object]] | None]]
    | None = None,
) -> RouteTable:
    """The table of a lock's `network` and the routes that each source lists.

    `identities` are the lock's `credential_identities`; `needs` gives, for each source
    and route key, the `position` of its manifest need and the identities its
    `credentials` map that need to. `addresses` pins a route key to where the broker
    connects (see the module). `packages` gives the declared ports of each selected
    network package, the first the one a route reaches unless it names another.
    `models` gives each selected package's digest and, for a latency model, its
    duration interface: port, path and parameter defaults (S9 9.6.9).

    Raises:
        ValueError: a source lists a route the network lacks, or a route's members do not
            say what this step reads.
    """
    routes_value = network.get("routes", {})
    assert isinstance(routes_value, Mapping)
    keys = sorted(routes_value)
    routes: list[Route] = []
    for index, key in enumerate(keys):
        body = routes_value[key]
        assert isinstance(body, Mapping)
        scheme = str(body.get("scheme", "https"))
        if scheme not in DEFAULT_PORTS:
            raise ValueError(f"route {key}: scheme {scheme!r}")
        port = int(body.get("port", DEFAULT_PORTS[scheme]))
        base = body.get("base")
        source = body.get("duration_source")
        duration = None
        computed = None
        if isinstance(source, Mapping) and source.get("kind") == "declared":
            if "duration" in source:
                duration = parse_duration(str(source["duration"]))
            else:
                computed = _computed(key, source, body.get("target"), models or {})
        timeout = body.get("timeout")
        target = body.get("target")
        limits = body.get("limits", {})
        assert isinstance(limits, Mapping)
        substitutions = body.get("substitutions", [])
        assert isinstance(substitutions, list)
        listed = body.get("credentials", [])
        assert isinstance(listed, list)
        routes.append(
            Route(
                index,
                key,
                scheme,
                "" if key == "*" else canonical_host(key),
                port,
                credentialed=bool(listed or substitutions),
                base=None if not isinstance(base, Mapping) else int(base["port"]),
                duration=duration,
                computed=computed,
                timeout=None if timeout is None else parse_duration(str(timeout)),
                address=(addresses or {}).get(key)
                or (
                    (str(body["pin"]["address"]), int(body["pin"]["port"]))
                    if isinstance(body.get("pin"), Mapping)
                    else None
                ),
                target=target
                if isinstance(target, str)
                else str(next(iter(target)))
                if isinstance(target, Mapping)
                else "deny",
                private=body.get("private") is True,
                methods=_list(body, "methods"),
                paths=_list(body, "paths"),
                query=_list(body, "query"),
                request_headers=_list(body, "request_headers", lower=True),
                response_headers=_list(body, "response_headers", lower=True),
                identities=tuple(sorted(map(str, listed))),
                substitutions=tuple(_substitution(item) for item in substitutions),
                max_body=int(str(body.get("max_body", MAX_BODY))),
                requests=_limit(limits.get("requests")),
                bytes=_limit(limits.get("bytes")),
                side_effects=body.get("side_effects") is True,
                package=_package_target(target, packages or {})[0],
                package_port=_package_target(target, packages or {}, port)[1],
            )
        )
    by_key = {route.key: route.index for route in routes}
    granted: dict[str, tuple[int, ...]] = {}
    for source, listed_routes in grants.items():
        missing = [name for name in listed_routes if name not in by_key]
        if missing:
            raise ValueError(f"{source} lists routes the network lacks: {missing}")
        granted[source] = tuple(sorted(by_key[name] for name in listed_routes))
    held: dict[str, Identity] = {}
    for identifier, identity in (identities or {}).items():
        if identity.get("use") != "mediated":
            continue
        host, path = _scope(identifier, identity.get("scope"))
        held[identifier] = Identity(
            identifier, str(identity.get("placeholder", "")), host, path
        )
    credentials: dict[str, dict[int, Grant]] = {}
    for source, by_route in (needs or {}).items():
        for key, (position, mapped) in by_route.items():
            if key in by_key and source in granted and by_key[key] in granted[source]:
                credentials.setdefault(source, {})[by_key[key]] = Grant(
                    position_of(position), tuple(sorted(mapped))
                )
    return RouteTable(
        tuple(routes),
        granted,
        held,
        credentials,
        {key: tuple(ports) for key, ports in (packages or {}).items()},
    )


def _computed(
    key: str,
    source: Mapping[str, object],
    target: object,
    models: Mapping[str, tuple[str, tuple[int, str, Mapping[str, object]] | None]],
) -> Computed:
    """The computed durations of route `key` (S4 4.5.7 item 3)."""
    if source.get("from") == "package":
        if not isinstance(target, Mapping) or "package" not in target:
            raise ValueError(f"route {key}: durations from a package need its target")
        digest, _ = models.get(str(target["package"]), ("", None))
        return computed_of("package", "", digest)
    model = source.get("model")
    if not isinstance(model, Mapping):
        raise ValueError(f"route {key}: a declared duration, package or model")
    package = str(model["package"])
    digest, interface = models.get(package, ("", None))
    if interface is None:
        raise ValueError(f"route {key}: package {package} is no latency model")
    parameters = model.get("parameters", {})
    assert isinstance(parameters, Mapping)
    return computed_of("model", package, digest, interface, parameters)


def _package_target(
    target: object, packages: Mapping[str, Sequence[int]], port: int = 0
) -> tuple[str, int]:
    """The key and the declared port of a route whose target is a package: the
    route's own port where the package declares it, else its first; `("", 0)` for any
    other target."""
    if not isinstance(target, Mapping) or "package" not in target:
        return "", 0
    key = str(target["package"])
    declared = list(packages.get(key, ()))
    if not declared:
        raise ValueError(f"the route's package {key} is not selected")
    return key, port if port in declared else declared[0]
