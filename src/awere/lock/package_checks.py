"""The planning checks of the selected network packages (spec S9 9.6.2 item 1, 9.6.9).

Each reads a `Context` (`awere.lock.check_context`). Route and credential checks
live in `awere.lock.network_checks`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from awere.base.lock.netpackage import PROTOCOLS_SERVED
from awere.base.refusal import Refusal, RefusalClass
from awere.base.refusing import validity
from awere.lock.check_context import Context, network_routes
from awere.lock.runspec import route_target

ENGINEERING = RefusalClass.ENGINEERING


def package_rules(ctx: Context) -> list[Refusal]:
    """The selected network packages (S9 9.6.2 item 1, 9.6.9): the names each claims,
    which its manifest declares and `names` narrows, each with a route to it and claimed
    once; each route to a package names a selected one and a port of `http`; the routes
    a package lists are routes of the run on names it declares, with no credential; a
    package's key is no instance's or group's name, since it is a source too."""
    routes = network_routes(ctx.spec)
    selections = ctx.spec.network.get("packages", {})
    assert isinstance(selections, Mapping)
    result: list[Refusal] = []
    claimed: dict[str, str] = {}
    sources = set(ctx.spec.instances) | {g.id for g in ctx.spec.dynamic_instances}
    for key, value in sorted(selections.items()):
        where = f"network package {key}"
        manifest = ctx.packages.get(key)
        if manifest is None:
            continue
        selection = cast(Mapping[str, object], value)
        if key in sources:
            result.append(
                validity(
                    "network_name_claimed_twice",
                    where,
                    f"{key} is also an instance or a group, and a package is a source of"
                    " its own requests",
                    "give the package another key",
                )
            )
        narrowed = cast(list[str], selection.get("names", list(manifest.names)))
        for name in narrowed:
            if name not in manifest.names:
                result.append(
                    validity(
                        "network_name_undeclared",
                        f"{where} names {name}",
                        f"the package's manifest does not declare the name {name}",
                        "list only names that the package serves: "
                        + ", ".join(manifest.names),
                    )
                )
                continue
            other = claimed.get(name)
            route = routes.get(name)
            target = None if route is None else route.get("target")
            if other is not None or (route is not None and target != {"package": key}):
                result.append(
                    validity(
                        "network_name_claimed_twice",
                        f"{where} names {name}",
                        f"the name {name} is claimed by "
                        + (
                            f"the package {other}"
                            if other
                            else "a route to another target"
                        ),
                        "let one package claim it, or narrow `names`",
                    )
                )
            elif route is None:
                result.append(
                    Refusal(
                        "network_need_unrouted",
                        f"{where} names {name}",
                        f"the package claims {name} and the run has no route with that"
                        " key, which states its time",
                        f'add a route {name} with target {{"package": "{key}"}}',
                        ENGINEERING,
                    )
                )
            claimed[name] = key
        for listed in cast(list[str], selection.get("network", [])):
            route = routes.get(listed)
            if (
                listed != "*"
                and "*" not in manifest.network
                and (listed not in manifest.network)
            ):
                result.append(
                    validity(
                        "network_name_undeclared",
                        f"{where} network {listed}",
                        f"the package's manifest does not declare that it reaches {listed}",
                        "list only the names the package declares in `network`",
                    )
                )
            if route is None:
                result.append(
                    Refusal(
                        "network_need_unrouted",
                        f"{where} network {listed}",
                        f"the package lists {listed} and the run has no route with that"
                        " key",
                        f"add a route {listed}, or take it out of the list",
                        ENGINEERING,
                    )
                )
            elif route.get("credentials") or route.get("substitutions"):
                result.append(
                    validity(
                        "credential_on_package",
                        f"{where} network {listed}",
                        "a package holds no credentialed route",
                        "list only routes without credentials and substitutions",
                    )
                )
    for key, route in sorted(routes.items()):
        target = route.get("target")
        if route_target(route) != "package":
            continue
        package = str(cast(Mapping[str, object], target)["package"])
        manifest = ctx.packages.get(package)
        if package not in selections:
            result.append(
                Refusal(
                    "network_need_unrouted",
                    f"route {key}",
                    f"its target names the package {package}, which the run does not"
                    " select",
                    f"select {package} in network.packages, or change the target",
                    ENGINEERING,
                )
            )
            continue
        if manifest is None:
            continue
        scheme = str(route.get("scheme", "https"))
        default = 80 if scheme == "http" else 443
        port = manifest.port_for(int(cast(int, route.get("port", default))))
        if port.protocol not in PROTOCOLS_SERVED:
            result.append(
                Refusal(
                    "network_protocol_unsupported",
                    f"route {key}",
                    f"it reaches port {port.port} of {package}, of protocol"
                    f" {port.protocol}, and this version serves http only",
                    "route a port of protocol http",
                    ENGINEERING,
                )
            )
    return result
