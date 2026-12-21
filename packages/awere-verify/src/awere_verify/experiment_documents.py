"""Reader rules for the authored documents carried by an experiment export."""

import ipaddress
from fractions import Fraction

from . import canonical, records
from .wire import (
    DATA_NAME,
    NAME,
    RELEASE_VERSION,
    component_name_ok,
    credential_identities,
    matches,
    require,
    validate_document,
)

NAMED = r"[a-z0-9][a-z0-9_-]{0,63}"
RESERVED = r"con|prn|aux|nul|com[1-9]|lpt[1-9]"
POINTER = r"(?:/(?:[^/~]|~[01])*)+"


def named_document(path, value, kind):
    """Validate the name, version, and complete authored body without planning it."""
    directory, _, filename = path.partition("/")
    name = filename.removesuffix(".json")
    require(
        directory == kind
        and filename.endswith(".json")
        and matches(NAMED, name)
        and not matches(RESERVED, name),
        f"{path}: invalid named document name",
    )
    form = "run-spec" if kind == "specs" else "change-set"
    format_ = "awere." + form
    require(
        type(value) is dict and value.get("format") == format_,
        f"{path}: /format is not {format_}",
    )
    version = value.get("version")
    require("version" in value, f"{path}: missing /version")
    require(
        type(version) is int and version == 1,
        f"{path}: {records.unsupported(format_, version, '1')}",
    )
    validate_document(f"{form}-{version}.0", value, path)
    if kind == "specs":
        _run_spec(value, path)
    else:
        _change_set(value, path)


def _digest(value):
    return not records.check(records.DIGEST, value)


def _named_component(ref, where):
    require("version" in ref, f"{where}/version: spec_version_missing")
    require(
        ref.keys() == {"component", "version"}
        and component_name_ok(ref["component"])
        and matches(RELEASE_VERSION, ref["version"]),
        f"{where}: invalid named component reference",
    )


def _named_data(ref):
    return (
        type(ref) is dict and ref.keys() == {"name"} and matches(DATA_NAME, ref["name"])
    )


def _watchdog(body, where):
    for key, sec in body.items():
        require(
            sec is None or type(sec) is int and sec > 0,
            f"{where}/watchdog/{key}: expected seconds or null",
        )


def _distinct(value, where):
    require(len(set(value)) == len(value), f"{where}: duplicate values")


def _subject(subject, components, where):
    require(
        subject["component"] in components, f"{where}/component: use a components key"
    )
    for key, value in subject.get("credentials", {}).items():
        require(
            matches(NAME, key) and matches(DATA_NAME, value),
            f"{where}/credentials: invalid entry",
        )
    for key, route in subject.get("network_bindings", {}).items():
        require(
            matches(NAME, key) and route != "*" and route in subject.get("network", []),
            f"{where}/network_bindings/{key}: invalid route binding",
        )
    for key, source in subject.get("data_bindings", {}).items():
        target = f"{where}/data_bindings/{key}"
        require(
            matches(DATA_NAME, key) and type(source) is dict,
            f"{target}: invalid data binding",
        )
        require("path" not in source, f"{target}: spec_path_reference")
        require(
            source.keys() == {"digest"}
            and _digest(source["digest"])
            or _named_data(source),
            f"{target}: invalid data reference",
        )
    _watchdog(subject.get("watchdog", {}), where)


def _edges(connections, instances, where, *, group=False):
    _distinct([(e["from"], e["to"]) for e in connections], where)
    for edge in connections:
        ends = [edge[k].split(".")[0] for k in ("from", "to")]
        if group:
            require(
                ends.count("instance") == 1, f"{where}: expected one group endpoint"
            )
            ends.remove("instance")
        require(all(n in instances for n in ends), f"{where}: unknown instance")


def _run_spec(doc, path):
    components, instances = doc["components"], doc["instances"]
    for key, ref in components.items():
        where = f"{path}/components/{key.replace('~', '~0').replace('/', '~1')}"
        if "." in key:
            require(
                component_name_ok(key) and matches(RELEASE_VERSION, ref),
                f'{where}: expected "{key}": "0.1.0" with an exact version',
            )
            continue
        require(
            matches(NAME, key) and type(ref) is dict,
            f'{where}: expected a label with {{"digest": "DIGEST"}} or a versioned component',
        )
        require("path" not in ref, f"{where}: spec_path_reference")
        if "component" in ref:
            _named_component(ref, where)
        else:
            require(
                ref.keys() == {"digest"} and _digest(ref["digest"]),
                f"{where}: invalid component reference",
            )
    for name, subject in instances.items():
        where = f"{path}/instances/{name}"
        require(
            matches(NAME, name) and name not in ("awere", "instance"),
            f"{where}: invalid name",
        )
        _subject(subject, components, where)
    _edges(doc.get("connections", []), instances, f"{path}/connections")
    groups = doc.get("dynamic_instances", [])
    _distinct([g["id"] for g in groups], f"{path}/dynamic_instances")
    for index, group in enumerate(groups):
        where = f"{path}/dynamic_instances/{index}"
        _subject(group, components, where)
        _distinct(group["managers"], f"{where}/managers")
        _edges(group["connections"], instances, f"{where}/connections", group=True)

    options = doc["options"]
    _watchdog(options.get("watchdog", {}), f"{path}/options")
    _distinct(
        [Fraction(t) for t in options.get("checkpoints", [])],
        f"{path}/options/checkpoints",
    )
    order = options.get("same_instant_order", {})
    for receiver, variant in order.get("receivers", {}).items():
        require(
            matches(NAME, receiver),
            f"{path}/options/same_instant_order: invalid receiver",
        )
        _distinct(
            variant.get("senders", []), f"{path}/options/same_instant_order/{receiver}"
        )
    _distinct(
        order.get("default", {}).get("senders", []),
        f"{path}/options/same_instant_order/default",
    )
    eager = doc.get("engineering", {}).get("eager_advance")
    if eager is not None:
        require(
            ("delta_min" in eager) == (eager["policy"] == "threshold"),
            f"{path}/engineering/eager_advance: delta_min belongs to threshold",
        )
    annotations = doc.get("annotations", {})
    require(
        len(canonical.encode(annotations)) <= 65536
        and all(
            matches(r"[a-z0-9][a-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", key)
            and not key.startswith("awere/")
            for key in annotations
        ),
        f"{path}/annotations: invalid keys or size",
    )
    credential_identities(doc.get("credential_identities", {}), path)
    network = doc.get("network", {})
    packages = network.get("packages", {})
    for name in packages:
        require(matches(NAME, name), f"{path}/network/packages/{name}: invalid name")
    package_routes = {
        route for item in packages.values() for route in item.get("network", [])
    }
    subject_routes = {
        route
        for unit in [*instances.values(), *groups]
        for route in unit.get("network", [])
    }
    for name, route in network.get("routes", {}).items():
        _route(
            route,
            name in package_routes and name not in subject_routes,
            f"{path}/network/routes/{name}",
        )


def _route(route, package_only, where):
    target = route["target"]
    recording = target.get("recording") if type(target) is dict else None
    to_package = (
        type(target) is dict
        and target.keys() == {"package"}
        and matches(NAME, target["package"])
    )
    to_recording = (
        type(target) is dict
        and target.keys() == {"recording"}
        and type(recording) is dict
        and {"run"} <= recording.keys() <= {"run", "route"}
        and all(type(value) is str and value for value in recording.values())
    )
    valid_target = target in ("real", "deny") or to_package or to_recording
    valid_cache = "cache" not in route or target == "real"
    require(valid_target and valid_cache, f"{where}/target: invalid route target")
    duration = route.get("duration_source")
    if duration is None:
        require(
            target == "deny" or package_only,
            f"{where}/duration_source: missing duration",
        )
    elif duration["kind"] == "declared":
        constant_or_model = bool({"duration", "model"} & duration.keys())
        from_package = to_package and duration.get("from") == "package"
        require(
            len(duration) == 2 and (constant_or_model or from_package),
            f"{where}/duration_source: invalid declared duration",
        )
    live_fields = {"timeout", "limits"} & route.keys()
    if to_recording:
        require(
            not live_fields and "side_effects" not in route,
            f"{where}: recording has live fields",
        )
    if target == "real" or to_package:
        require(len(live_fields) == 2, f"{where}: timeout and limits required")
    if target == "real":
        require("side_effects" in route, f"{where}/side_effects: required")
    for limit in route.get("limits", {}).values():
        require(
            limit == "none" or type(limit) is int and limit >= 0,
            f"{where}/limits: invalid limit",
        )
    if "pin" in route:
        raw = route["pin"]["address"]
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            address = None
        require(
            address and address.is_loopback and str(address) == raw,
            f"{where}/pin/address: invalid loopback",
        )
    for sub in route.get("substitutions", []):
        require(
            {"value", "placeholder"}
            <= sub.keys()
            <= {"value", "placeholder", "request"}
            or {"field"} <= sub.keys() <= {"field", "derived"}
            and matches(POINTER, sub["field"]),
            f"{where}/substitutions: invalid selection",
        )


def _change_set(doc, path):
    for index, change in enumerate(doc["changes"]):
        where = f"{path}/changes/{index}"
        ok = change["kind"] != "set_config" or ("set" in change) != ("config" in change)
        require(ok, f"{where}: give exactly one of config and set")
        if change["kind"] == "rebind":
            ref = change["component"]
            if type(ref) is str:
                require(_digest(ref), f"{where}/component: spec_path_reference")
            elif type(ref) is dict and "component" in ref:
                _named_component(ref, f"{where}/component")
            else:
                require(
                    type(ref) is dict
                    and {"package_digest"}
                    <= ref.keys()
                    <= {"package_digest", "manifest"}
                    and all(_digest(value) for value in ref.values()),
                    f"{where}/component: invalid rebind",
                )
        if change["kind"] == "settings":
            require(
                change.get("hold_timeout", 1) > 0,
                f"{where}/hold_timeout: must be positive",
            )
            for limits in change.get("watchdog", {}).values():
                _watchdog(limits, where)
            require(
                all(v == "none" for v in change.get("retry", {}).values()),
                f"{where}/retry: invalid setting",
            )
