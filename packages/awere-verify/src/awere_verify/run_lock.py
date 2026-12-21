"""Read the S6B lock while preserving the original object identity."""

import ipaddress
import re
from fractions import Fraction
from math import ceil

from . import wire
from .records import LOCKED_RECORDING, recording_selector, unsupported

LOCK_FORMAT = "awere.lock"


PRIVATE = tuple(
    map(
        ipaddress.ip_network,
        ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"),
    )
)
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def valid_host(host, private):
    """S9 9.6.2 accepts a canonical name or a single private literal."""
    if private:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return False
        return (
            host == str(address)
            and "%" not in host
            and host != "fd00:ec2::254"
            and any(address in block for block in PRIVATE)
        )
    labels = host.split(".")
    valid_name = len(host) <= 253 and not labels[-1].isdigit()
    return valid_name and all(map(LABEL.fullmatch, labels))


def read_lock(lock, label):
    """Check the closed lock shape and its semantic constraints."""
    if type(lock) is not dict or lock.get("format") != LOCK_FORMAT:
        raise wire.Invalid(f"{label}: not an {LOCK_FORMAT} document")
    version = lock.get("version", 1)
    if type(version) is not int or version != 1:
        raise wire.Invalid(
            f"{label} /version: {unsupported(LOCK_FORMAT, version, '1')}"
        )
    wire.validate_document("lock-1.0", lock, label)
    wire.credential_identities(lock["credential_identities"], label)
    verify_constraints(lock, label)
    return lock


def verify_constraints(lock, label):
    def check(condition, pointer):
        wire.require(condition, f"{label}: invalid at {pointer}")

    def duration(value, pointer):
        try:
            seconds = Fraction(value["seconds"])
        except (ValueError, ZeroDivisionError):
            raise wire.Invalid(f"{label}: invalid at {pointer}/seconds") from None
        check(value["ticks"] == ceil(seconds * lock["timebase"]), pointer + "/ticks")
        return seconds

    network = lock["network"]
    for key, route in network.get("routes", {}).items():
        target = route["target"]
        at = f"/network/routes/{key}"
        if isinstance(target, dict) and "recording" in target:
            pointer = at + "/target"
            wire.form_check(LOCKED_RECORDING, target, label + pointer)
            check(not {"timeout", "limits", "side_effects"} & route.keys(), pointer)
            packages = network.get("packages", {}).values()
            check(
                all(key not in package.get("network", []) for package in packages),
                pointer,
            )
        lists = {"cache", "recording"} & route.keys()
        if lists:
            check(target == "real" and len(lists) == 1, at)
            wire.form_check(recording_selector, route[lists.pop()], label + at)
        private = route.get("private")
        host = key if private else key.lower().rstrip(".")
        check(key == "*" and not private or valid_host(host, private), at)
    clock = lock["clock"]
    check(("pacing" in clock) == (clock["kind"] == "real_time"), "/clock")
    end = lock["end"]
    check(bool(end.get("max_messages", True)), "/end/max_messages")
    if "pacing" in clock:
        duration(clock["pacing"], "/clock/pacing")
    if "logical_end" in end:
        duration(end["logical_end"], "/end/logical_end")
    checkpoints = lock["checkpoints"]
    times = [duration(row, f"/checkpoints/{i}") for i, row in enumerate(checkpoints)]
    check(times == sorted(set(times)), "/checkpoints")
    features = lock["protocol"]["features"]
    check(len(features) == len(set(features)), "/protocol/features")
    for i, injection in enumerate(lock["injections"]):
        duration(injection["at"], f"/injections/{i}/at")
    names = lock["instances"].keys()
    for i, edge in enumerate(lock["connections"]):
        endpoints = {value.partition(".")[0] for value in edge.values()}
        check(endpoints <= names, f"/connections/{i}")
    schema_key = rf"[A-Za-z0-9][A-Za-z0-9_.:-]*@{wire.SCHEMA_VERSION}"
    for key in lock["schemas"]:
        check(wire.matches(schema_key, key), f"/schemas/{key}")
    subjects = [(f"/instances/{name}", row) for name, row in lock["instances"].items()]
    for i, row in enumerate(lock["dynamic_instances"]):
        check(row["id"] not in lock["instances"], f"/dynamic_instances/{i}/id")
        subjects.append((f"/dynamic_instances/{i}", row))
    check(all(wire.matches(wire.NAME, name) for name in names), "/instances")
    order = lock["same_instant_order"]
    check(order["receivers"].keys() <= names, "/same_instant_order/receivers")
    for path, variant in [
        ("default", order["default"]),
        *((f"receivers/{key}", value) for key, value in order["receivers"].items()),
    ]:
        senders = variant.get("senders", [])
        pointer = f"/same_instant_order/{path}/senders"
        unique = set(senders)
        check(len(senders) == len(unique) and unique <= names, pointer)
    for path, row in subjects:
        if "lookahead" in row:
            duration(row["lookahead"], path + "/lookahead")
        acceptance = row.get("input_acceptance", {})
        if acceptance:
            check(
                ("period" in acceptance) == (acceptance["kind"] == "sampled"),
                path + "/input_acceptance",
            )
        if "period" in acceptance:
            duration(acceptance["period"], path + "/input_acceptance/period")
            check(acceptance["period"]["ticks"] > 0, path + "/input_acceptance/period")
        check(
            all(wire.matches(wire.NAME, port) for port in row.get("port_kinds", {})),
            path + "/port_kinds",
        )
        managers = row.get("managers", [])
        check(len(managers) == len(set(managers)), path + "/managers")
        for name, value in row["watchdog"].items():
            check(
                value is None or type(value) is int and value > 0,
                f"{path}/watchdog/{name}",
            )
        for key, binding in row.get("network_bindings", {}).items():
            check(
                binding in row["network"] and "*" not in binding,
                f"{path}/network_bindings/{key}",
            )
        for key, source in row.get("data_bindings", {}).items():
            check(
                wire.matches(wire.DATA_NAME, key) and bool(source),
                f"{path}/data_bindings/{key}",
            )
        check(row.get("deterministic", True) is True, path + "/deterministic")
        program, *args = row["launch"]["host"]
        check(wire.path_ok(program) and "\\" not in program, path + "/launch/host/0")
        for i, argument in enumerate(args, 1):
            check("\0" not in argument, f"{path}/launch/host/{i}")
