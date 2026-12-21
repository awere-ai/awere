"""The network at planning (spec S9 9.6.2, 9.8; S6 6.6): names, routes, pins,
addresses and credentials.

The names each instance and group lists and declares, and their routes; what a route
may hold (its address, pin, scheme, policy, credentials and substitutions); the time of
a route (S4 4.5.6, 4.5.7); every credential grant; the mediator's confinement; and the
list of `awere run --plan`. The checks of the selected network packages are
`awere.lock.package_checks`. Each check reads a `Context` (`awere.lock.check_context`).
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from importlib.util import find_spec
from typing import cast

from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.hosts import route_host_problem
from awere.base.lock.credentials import NETWORK_USES, CredentialIdentity
from awere.base.refusal import Notice, Refusal, RefusalClass
from awere.base.refusing import validity
from awere.lock.check_context import (
    Context,
    DeclaredName,
    NetworkNeed,
    NetworkUse,
    network_routes,
)
from awere.lock.runspec import route_target

VALIDITY = RefusalClass.VALIDITY
ENGINEERING = RefusalClass.ENGINEERING

POLICY_MEMBERS = ("methods", "paths", "query", "request_headers", "response_headers")
"""The policy members that a credentialed route states in full (S9 9.6.2 item 6)."""


def tls_available() -> bool:
    """Whether `cryptography`, which TLS termination needs (S9 9.7.6), is installed."""
    return find_spec("cryptography") is not None


def route_time_unprovable(ctx: Context) -> list[Refusal]:
    """A measured component with a `declared` route (S4 4.5.6, S9 9.6.2): a running
    component is not paused during a request, so its wall time cannot be replaced by a
    declared duration."""
    routes = ctx.spec.network.get("routes", {})
    if not isinstance(routes, Mapping):
        return []
    listed = [
        (f"instance {name}", instance.component, instance.network)
        for name, instance in sorted(ctx.spec.instances.items())
    ] + [
        (f"group {group.id}", group.component, group.network)
        for group in ctx.spec.dynamic_instances
    ]
    result = []
    for where, component_key, granted in listed:
        component = ctx.components.get(component_key)
        if component is None or component.manifest.duration_kind != "measured":
            continue
        for key in granted:
            route = routes.get(key)
            source = (
                route.get("duration_source") if isinstance(route, Mapping) else None
            )
            if isinstance(source, Mapping) and source.get("kind") == "declared":
                result.append(
                    Refusal(
                        "route_time_unprovable",
                        f"{where} network {key}",
                        f"{where} is measured and the route {key} has a declared "
                        "duration: a running component is not paused during a request",
                        f"give the route {key} the duration source measured, or use a "
                        "component with declared durations",
                        RefusalClass.VALIDITY,
                    )
                )
    return result


def route_durations(ctx: Context) -> list[Refusal]:
    """Where a route's `declared` durations come from (S4 4.5.7 item 3): exactly one
    of a constant `duration`, `from: "package"` on a route whose target is a package,
    or a `model`, a selected package with a duration interface, whose parameters the
    route may override but not add to."""
    result: list[Refusal] = []
    for key, route in sorted(network_routes(ctx.spec).items()):
        source = route.get("duration_source")
        if not isinstance(source, Mapping) or source.get("kind") != "declared":
            continue
        where = f"route {key} duration_source"
        given = [name for name in ("duration", "from", "model") if name in source]
        if len(given) != 1 or source.get("from", "package") != "package":
            result.append(
                validity(
                    "route_duration_invalid",
                    where,
                    "a declared duration is a constant, from the package, or from a"
                    f" latency model, exactly one; it has {', '.join(given) or 'none'}",
                    'give one of duration, from: "package", or model',
                )
            )
            continue
        if "from" in source and route_target(route) != "package":
            result.append(
                validity(
                    "route_duration_invalid",
                    where,
                    "durations from the package need a route whose target is a package",
                    "give the route a constant duration or a latency model",
                )
            )
        model = source.get("model")
        if not isinstance(model, Mapping):
            continue
        package = str(model.get("package"))
        manifest = ctx.packages.get(package)
        selections = ctx.spec.network.get("packages", {})
        if not isinstance(selections, Mapping) or package not in selections:
            result.append(
                validity(
                    "latency_model_unknown",
                    where,
                    f"the latency model {package} is not a selected network package",
                    f"select {package} in network.packages",
                )
            )
            continue
        if manifest is None:
            continue  # its resolution is refused already
        if manifest.duration is None:
            result.append(
                validity(
                    "latency_model_unknown",
                    where,
                    f"the package {package} declares no duration interface",
                    "name a package that declares `duration` in its manifest",
                )
            )
            continue
        parameters = model.get("parameters", {})
        unknown = sorted(
            set(cast(Mapping[str, object], parameters))
            - set(manifest.duration.parameters)
        )
        if unknown:
            result.append(
                validity(
                    "latency_param_unknown",
                    where,
                    f"the latency model {package} has no parameter "
                    + ", ".join(unknown),
                    "override only the parameters it declares: "
                    + ", ".join(sorted(manifest.duration.parameters)),
                )
            )
    return result


def network_uses(ctx: Context) -> list[NetworkUse]:
    """Every instance, then every group, whose component was resolved."""
    result = []
    for name, instance in sorted(ctx.spec.instances.items()):
        component = ctx.components.get(instance.component)
        if component is not None:
            result.append(
                NetworkUse(
                    name,
                    f"instance {name}",
                    component,
                    instance.network,
                    instance.network_bindings,
                    instance.credentials,
                    instance.launch.environment,
                    instance.allow_insecure_credentials,
                )
            )
    for group in ctx.spec.dynamic_instances:
        component = ctx.components.get(group.component)
        if component is not None:
            result.append(
                NetworkUse(
                    f"group {group.id}",
                    f"group {group.id}",
                    component,
                    group.network,
                    group.network_bindings,
                    group.credentials,
                    group.launch.environment,
                    group.allow_insecure_credentials,
                )
            )
    return result


def route_of(
    name: str,
    listed: tuple[str, ...],
    routes: Mapping[str, object],
    bindings: Mapping[str, str] | None = None,
    *,
    bound: bool = False,
) -> str | None:
    """The route by which a use reaches `name`: its own, else `*`, else none."""
    key = (bindings or {}).get(name) if bound else name
    if (
        key is not None
        and (not bound or key != "*")
        and key in listed
        and key in routes
    ):
        return key
    if name != "*" and "*" in listed and "*" in routes:
        return "*"
    return None


def network_needs(
    use: NetworkUse, routes: Mapping[str, object]
) -> tuple[dict[str, NetworkNeed], dict[str, NetworkNeed]]:
    """The needs on the names that `use` routes by their own route, and those on names
    that only `*` reaches, by need name. A need on an unrouted name is absent."""
    routed: dict[str, NetworkNeed] = {}
    wildcard: dict[str, NetworkNeed] = {}
    for declared in use.component.manifest.network:
        route = route_of(
            declared.name, use.listed, routes, use.bindings, bound=declared.bound
        )
        for credential in declared.credentials:
            need = NetworkNeed(
                declared.name,
                route,
                cast(str, credential["name"]),
                cast(Mapping[str, JsonValue], credential["position"]),
                cast(Mapping[str, JsonValue], credential["placeholder"]),
            )
            if route is not None and route != "*":
                routed[need.need] = need
            elif route is not None:
                wildcard[need.need] = need
    return routed, wildcard


def _route_credentials(route: Mapping[str, JsonValue]) -> list[str]:
    found = route.get("credentials")
    return (
        [item for item in found if isinstance(item, str)]
        if isinstance(found, list)
        else []
    )


def _substitutions(route: Mapping[str, JsonValue]) -> list[Mapping[str, JsonValue]]:
    found = route.get("substitutions")
    return (
        [item for item in found if isinstance(item, dict)]
        if isinstance(found, list)
        else []
    )


def _positions_differ(
    use: NetworkUse, routed: Mapping[str, NetworkNeed]
) -> list[Refusal]:
    """All of one instance's grants on a route share one position (S9 9.8)."""
    by_route: dict[str, set[bytes]] = {}
    for need_name, need in routed.items():
        if need_name in use.granted:
            by_route.setdefault(cast(str, need.route), set()).add(
                canonical_bytes(dict(need.position))
            )
    return [
        Refusal(
            "route_credential_positions_differ",
            f"{use.where} network {key}",
            f"the needs granted on the route {key} sit at {len(found)} positions, and"
            " the mediator compares and replaces at one",
            f"grant the needs on {key} that share one position, or declare one"
            " position for them",
            VALIDITY,
        )
        for key, found in sorted(by_route.items())
        if len(found) > 1
    ]


def _placeholder_variables(
    use: NetworkUse, routed: Mapping[str, NetworkNeed]
) -> list[Refusal]:
    """`launch.environment` does not set the variable of a placeholder (S9 9.8)."""
    result = []
    for need_name, need in sorted(routed.items()):
        variable = need.placeholder.get("environment")
        if need_name in use.granted and variable in (
            "AWERE_NETWORK_BINDINGS",
            "AWERE_DATA_MOUNTS",
        ):
            result.append(
                Refusal(
                    "placeholder_variable_taken",
                    f"the placeholder of the need {need_name} of {use.where}",
                    f"{variable} is reserved for framework data and network handles",
                    "choose another placeholder environment variable in the component",
                    VALIDITY,
                )
            )
            continue
        if need_name in use.granted and variable in use.environment:
            result.append(
                Refusal(
                    "placeholder_variable_taken",
                    f"the launch environment of {use.where}",
                    f"the need {need_name} reads its placeholder from {variable}, which"
                    " the launch environment sets too",
                    f"leave {variable} out of launch.environment",
                    VALIDITY,
                )
            )
    return result


def network_names(ctx: Context) -> list[Refusal]:
    """The names an instance lists and declares (S9 9.6.2): only declared names, `*` in
    the manifest covering every name; a route for every required name, which `*` meets
    for a name without a credential; no network on a `driving: real` component
    (S9 9.6.2); no credential on `*` in a manifest (S9 9.8)."""
    routes = network_routes(ctx.spec)
    result = []
    for use in network_uses(ctx):
        manifest = use.component.manifest
        declared = {item.name for item in manifest.network if not item.bound}
        bound_names = {item.name for item in manifest.network if item.bound}
        for name, key in sorted(use.bindings.items()):
            if name not in bound_names:
                result.append(
                    validity(
                        "network_name_undeclared",
                        f"{use.where} network_bindings {name}",
                        f"the manifest declares no bound name {name}",
                        "bind only names declared with bound: true",
                    )
                )
            if key == "*" or key not in use.listed:
                result.append(
                    validity(
                        "network_binding_invalid",
                        f"{use.where} network_bindings {name}",
                        f"the binding {key} must be a named route listed in network",
                        "list the bound route in network and bind to its key",
                    )
                )
        if use.listed and manifest.driving == "real":
            result.append(
                Refusal(
                    "network_on_real_component",
                    f"{use.where} network",
                    "a driving: real component has no advance, so no request of it has"
                    " an execution",
                    f"leave network out of {use.where}",
                    VALIDITY,
                )
            )
        if "*" not in declared:
            result += [
                Refusal(
                    "network_name_undeclared",
                    f"{use.where} network {key}",
                    f"the component's manifest does not declare the name {key}",
                    "list only the names that the manifest declares, or ask the"
                    " component's author to declare it",
                    VALIDITY,
                )
                for key in use.listed
                if key not in declared and key not in use.bindings.values()
            ]
        result += [
            Refusal(
                "network_need_unrouted",
                f"{use.where} network {key}",
                f"{use.where} lists {key} and the run has no route with that key",
                f"add a route {key} to the run's network, or take {key} out of the list",
                ENGINEERING,
            )
            for key in use.listed
            if key not in routes
        ]
        for item in manifest.network:
            if item.name == "*" and item.credentials:
                result.append(
                    Refusal(
                        "credential_on_wildcard",
                        f"{use.where} network *",
                        "the manifest declares a credential on *, and * takes none",
                        "ask the component's author to declare the credential on a name",
                        VALIDITY,
                    )
                )
            route = route_of(
                item.name, use.listed, routes, use.bindings, bound=item.bound
            )
            if (
                item.optional
                or route == item.name
                or (item.bound and route is not None and route != "*")
                or (route == "*" and not item.credentials)
            ):
                continue
            result.append(
                Refusal(
                    "network_need_unrouted",
                    f"{use.where} network {item.name}",
                    (
                        f"the component's bound name {item.name} has no route through network_bindings"
                        if item.bound
                        else f"the component needs the name {item.name}"
                        + (", with a credential," if item.credentials else "")
                        + " and the instance has no route to it"
                    ),
                    (
                        f"list a route in {use.where} network and bind it with "
                        f"network_bindings: {{{item.name}: ROUTE}}"
                        if item.bound
                        else f"give the run a route {item.name} and list it in {use.where}"
                        + ("" if item.credentials else ", or list *")
                    ),
                    ENGINEERING,
                )
            )
    return result


def route_rules(ctx: Context) -> list[Refusal]:
    """What a route may hold (S9 9.6.2, 9.8): its address, its credentials and
    substitutions, the identities they name and their scopes, and unique placeholders."""
    identities = ctx.spec.credential_identities
    owners: dict[str, set[str]] = {}
    for identifier, identity in identities.items():
        if identity.placeholder is not None:
            owners.setdefault(identity.placeholder, set()).add(identifier)
    result = []
    for key, route in sorted(network_routes(ctx.spec).items()):
        where = f"route {key}"
        result += address_rules(key, route)
        result += _pin_rules(key, route, network_routes(ctx.spec))
        target = route_target(route)
        packages = ctx.spec.network.get("packages", {})
        if (
            target == "recording"
            and isinstance(packages, Mapping)
            and any(
                isinstance(package, Mapping)
                and key in cast(list[str], package.get("network", []))
                for package in packages.values()
            )
        ):
            result.append(
                validity(
                    "route_target_invalid",
                    where,
                    "a network package has no logical position to use a recording",
                    "record the route that instances use to reach the package",
                )
            )
        credentials = _route_credentials(route)
        substitutions = _substitutions(route)
        credentialed = bool(credentials or substitutions)
        if key == "*" and credentials:
            result.append(
                validity(
                    "credential_on_wildcard",
                    where,
                    "a client chooses the destinations under *, and * takes no credential",
                    "name the destination of the credential as a route of its own",
                )
            )
        if key == "*" and substitutions:
            result.append(
                validity(
                    "substitution_on_wildcard",
                    where,
                    "a client chooses the destinations under *, and a substitution would"
                    " bring their responses to the credential process",
                    "put the substitutions on a route of their own name",
                )
            )
        if target == "package" and credentialed:
            result.append(
                validity(
                    "credential_on_package",
                    where,
                    "a route to a network package takes no credential or substitution",
                    "leave credentials and substitutions out of the route",
                )
            )
        if route.get("scheme", "https") == "https" and not tls_available():
            result.append(
                Refusal(
                    "network_tls_unavailable",
                    where,
                    "an https route needs TLS terminated with a certificate authority"
                    " of the attempt, and the cryptography package is not installed",
                    "reinstall awere with its required cryptography dependency, or route the name with scheme http",
                    ENGINEERING,
                )
            )
        if route.get("scheme") == "http" and credentialed:
            result.append(
                validity(
                    "credential_without_tls",
                    where,
                    "credentials and substitutions need TLS, and the route is http",
                    "use https for the route, or leave its credentials out",
                )
            )
        if credentialed and (target == "real"):
            missing = [member for member in POLICY_MEMBERS if member not in route]
            if missing:
                result.append(
                    validity(
                        "route_policy_incomplete",
                        where,
                        f"a credentialed route states its policy in full; it has no"
                        f" {', '.join(missing)}",
                        "state every policy list, [] where nothing passes",
                    )
                )
        for identifier in credentials:
            result += _named_identity(
                f"{where} credential {identifier}", identifier, "mediated", identities
            )
            identity = identities.get(identifier)
            if identity is not None and identity.use == "mediated":
                problem = scope_problem(identity.scope, key, route)
                if problem is not None:
                    result.append(
                        _grant_mismatch(f"{where} credential {identifier}", problem)
                    )
        for index, rule in enumerate(substitutions):
            stopped = f"{where} substitution {index}"
            if "field" in rule and ("derived" not in rule or "placeholder" in rule):
                result.append(
                    validity(
                        "field_rule_not_derived",
                        stopped,
                        "the value at a field changes, so its placeholder is derived",
                        "give the rule {derived: {key, prefix}} in place of a placeholder",
                    )
                )
            value = rule.get("value")
            if isinstance(value, str):
                result += _named_identity(stopped, value, "substitution", identities)
                placeholder = rule.get("placeholder")
                if isinstance(placeholder, str):
                    owners.setdefault(placeholder, set()).add(value)
            derived = rule.get("derived")
            if isinstance(derived, dict) and isinstance(derived.get("key"), str):
                result += _named_identity(
                    stopped, cast(str, derived["key"]), "substitution_key", identities
                )
    shared = sorted(sorted(found) for found in owners.values() if len(found) > 1)
    result += [
        validity(
            "placeholder_not_unique",
            f"the placeholders of {', '.join(found)}",
            "they share a fixed placeholder, and a placeholder selects one identity",
            "give each identity a placeholder of its own",
        )
        for found in shared
    ]
    return result


def _pin_rules(
    key: str,
    route: Mapping[str, JsonValue],
    routes: Mapping[str, Mapping[str, JsonValue]],
) -> list[Refusal]:
    pin = route.get("pin")
    if not isinstance(pin, dict):
        return []
    problem = None
    try:
        ipaddress.ip_address(key)
        address_key = True
    except ValueError:
        address_key = False
    if key == "*" or address_key or route.get("private") is True:
        problem = "a pin needs a name key and cannot be private"
    elif not (route_target(route) == "real"):
        problem = "a pin needs a route that can go live"
    try:
        address = ipaddress.ip_address(str(pin["address"]))
        if str(address) != pin["address"] or not (
            address.version == 4
            and address.is_loopback
            or address == ipaddress.IPv6Address("::1")
        ):
            problem = "the pin address must be canonical loopback (127.0.0.0/8 or ::1)"
    except ValueError:
        problem = "the pin address must be canonical loopback (127.0.0.0/8 or ::1)"
    reserved = {18080}  # the proxy port, network.table.PROXY_PORT (S9 9.6.4)
    for other in routes.values():
        base = other.get("base")
        if isinstance(base, dict):
            reserved.add(cast(int, base["port"]))
    if pin["port"] in reserved:
        problem = "the pin port is the proxy port or a base port of this run"
    return (
        []
        if problem is None
        else [
            validity(
                "route_pin_invalid",
                f"route {key}",
                problem,
                "pin a live named route to a canonical loopback address and a service port",
            )
        ]
    )


def _named_identity(
    stopped: str,
    identifier: str,
    use: str,
    identities: Mapping[str, CredentialIdentity],
) -> list[Refusal]:
    identity = identities.get(identifier)
    if identity is None:
        return [
            Refusal(
                "credential_id_unknown",
                stopped,
                f"unknown credential id {identifier}",
                "declare the identity in the run spec's credential_identities",
                VALIDITY,
            )
        ]
    if identity.use != use:
        return [
            _grant_mismatch(stopped, f"the identity {identifier} has not the use {use}")
        ]
    return []


def scope_problem(
    scope: JsonValue, key: str, route: Mapping[str, JsonValue]
) -> str | None:
    """Why the route's name and paths do not lie below `scope`, a host and path prefix
    (S9 9.8 item 2), or None."""
    if not isinstance(scope, str):
        return "the scope of a mediated identity is a host and path prefix"
    host, slash, rest = scope.partition("/")
    prefix = "/" + rest if slash else "/"
    if host.lower().rstrip(".") != key.lower().rstrip("."):
        return f"the route {key} lies outside the scope host {host}"
    paths = route.get("paths")
    for path in paths if isinstance(paths, list) else []:
        if not isinstance(path, str) or not (
            path == prefix
            or path.startswith(prefix if prefix.endswith("/") else prefix + "/")
        ):
            return f"the path {path} of the route lies outside the scope {scope}"
    return None


def address_rules(key: str, route: Mapping[str, JsonValue]) -> list[Refusal]:
    """A key that is an address is one private address with `private: true`, and
    `private` is on no name (S9 9.6.2 item 8)."""
    why = route_host_problem(key, route.get("private") is True)
    if why is None:
        return []
    return [
        validity(
            "route_address_refused",
            f"route {key}",
            why,
            "use a host name of at most 253 characters with dot-separated parts of "
            "1 to 63 ASCII letters, digits or inner hyphens and a nonnumeric last "
            "part, or one canonical private address with private: true",
        )
    ]


def network_listing(ctx: Context) -> tuple[DeclaredName, ...]:
    """What each instance and group declares, with its route, target and grants."""
    routes = network_routes(ctx.spec)
    result = []
    for use in network_uses(ctx):
        routed, _ = network_needs(use, routes)
        for item in use.component.manifest.network:
            route = route_of(
                item.name, use.listed, routes, use.bindings, bound=item.bound
            )
            needs = tuple(
                (
                    NetworkNeed(
                        item.name,
                        route,
                        cast(str, credential["name"]),
                        cast(Mapping[str, JsonValue], credential["position"]),
                        cast(Mapping[str, JsonValue], credential["placeholder"]),
                    ),
                    use.granted.get(cast(str, credential["name"]))
                    if credential["name"] in routed
                    else None,
                )
                for credential in item.credentials
            )
            result.append(
                DeclaredName(
                    use.where,
                    item.name,
                    item.optional,
                    route,
                    None if route is None else routes[route].get("target"),
                    needs,
                )
            )
    return tuple(result)


def credential_grants(ctx: Context) -> list[Refusal]:
    """Every need has a grant of a known identity, with compatible use and scope.

    The needs of an instance are its manifest's `credentials` and the needs on the
    network names it routes (S9 9.8): an optional name with no route is absent,
    with no grant, and a name that only `*` reaches takes no credential."""
    result = []
    identities = ctx.spec.credential_identities
    for identifier, identity in identities.items():
        if identity.use in NETWORK_USES:
            continue  # served by routes (S9 9.8)
        if identity.use != "insecure_plaintext":
            result.append(
                Refusal(
                    "credential_use_unsupported",
                    f"credential identity {identifier}",
                    f"{identity.use}: not supported by this implementation",
                    "use insecure_plaintext",
                    VALIDITY,
                )
            )
    routes = network_routes(ctx.spec)
    for use in network_uses(ctx):
        instance_name, component, granted = use.label, use.component, use.granted
        needs = {need.name: need for need in component.manifest.credentials}
        routed, wildcard = network_needs(use, routes)
        for need in needs.values():
            if need.use != "insecure_plaintext":
                result.append(
                    Refusal(
                        "credential_use_unsupported",
                        f"credential need {instance_name}.{need.name}",
                        f"{need.use}: not supported by this implementation",
                        "use insecure_plaintext",
                        VALIDITY,
                    )
                )
        on_wildcard = sorted((set(granted) & set(wildcard)) - set(routed) - set(needs))
        for need_name in on_wildcard:
            result.append(
                Refusal(
                    "credential_on_wildcard",
                    f"credential grant {instance_name}.{need_name}",
                    f"the need is on {wildcard[need_name].name}, which only the route *"
                    " reaches, and * takes no credential",
                    f"route {wildcard[need_name].name} itself, or leave the grant out",
                    VALIDITY,
                )
            )
        outside = sorted(set(granted) - set(needs) - set(routed) - set(on_wildcard))
        if outside:
            result.append(
                Refusal(
                    "credential_need_not_declared",
                    f"{instance_name} granted credential need(s) {', '.join(outside)}",
                    "the grant is outside the needs that the component's manifest"
                    " declares, or on a network name that the instance does not route",
                    "grant only declared needs, or ask the component's author to declare them",
                    VALIDITY,
                )
            )
        missing = sorted((set(needs) | set(routed)) - set(granted))
        if missing:
            result.append(
                Refusal(
                    "credential_grant_missing",
                    f"credential needs of {instance_name}",
                    f"needs without a grant: {', '.join(missing)}",
                    "grant a credential id to every need",
                    VALIDITY,
                )
            )
        for need_name, identifier in sorted(granted.items()):
            identity = identities.get(identifier)
            where = f"credential grant {instance_name}.{need_name}"
            if identity is None:
                result.append(
                    Refusal(
                        "credential_id_unknown",
                        where,
                        f"unknown credential id {identifier}",
                        "declare the identity in the run spec's credential_identities",
                        VALIDITY,
                    )
                )
            elif need_name in needs and (
                identity.use != needs[need_name].use
                or identity.scope != needs[need_name].scope
            ):
                result.append(_grant_mismatch(where))
            elif need_name in routed and need_name not in needs:
                key = cast(str, routed[need_name].route)
                if identity.use != "mediated":
                    result.append(
                        _grant_mismatch(
                            where, "a need on a network name takes the use mediated"
                        )
                    )
                elif identifier not in _route_credentials(routes[key]):
                    result.append(
                        _grant_mismatch(
                            where, f"the route {key} does not name the identity"
                        )
                    )
        result += _positions_differ(use, routed)
        result += _placeholder_variables(use, routed)
        plaintext = [n for n in granted if n not in routed and n not in wildcard]
        if plaintext and not use.allowed:
            result.append(
                Refusal(
                    "credential_plaintext_not_allowed",
                    f"plaintext credentials for {instance_name}",
                    "an instance that receives a plaintext credential requires explicit allowance",
                    "set allow_insecure_credentials: true for this instance or group",
                    VALIDITY,
                )
            )
    return result


def _grant_mismatch(
    where: str,
    why: str = "the credential identity's use or scope differs from the need",
) -> Refusal:
    return Refusal(
        "credential_grant_mismatch",
        where,
        why,
        "grant an identity with the declared use and scope",
        VALIDITY,
    )


def mediator_confinement(ctx: Context) -> tuple[list[Refusal], list[Notice]]:
    """Check the mediator's Landlock prerequisite before any process starts."""
    if not network_routes(ctx.spec):
        return [], []
    levels = [
        use.isolation or ctx.spec.options.isolation
        for use in [*ctx.spec.instances.values(), *ctx.spec.dynamic_instances]
        if use.network
    ]
    if ctx.spec.network.get("packages") or not levels:
        levels.append(ctx.spec.options.isolation)
    if any(level in ("L2", "L3", "L4") for level in levels):
        if ctx.support.mediator_confined:
            return [], []
        return [
            Refusal(
                "mediator_unconfined",
                "planning the network mediator",
                "the machine provides Landlock ABI below 4",
                "use a machine with Landlock ABI 4 or above, or use debug isolation",
                ENGINEERING,
            )
        ], []
    return [], [
        Notice(
            "mediator_unconfined",
            "the debug mediator runs without Landlock; debug promises no containment",
        )
    ]
