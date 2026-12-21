"""Bound network names and causal loopback pins (S2, S6A/B, S9 9.6.2/9.8)."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from awere.base.lock.manifest import Manifest
from awere.base.lock.reading import DeclarationError
from awere.base.refusal import RefusalClass
from awere.launch.local import _debug_listener
from awere.localrun.network import route_table
from awere.lock.lock import Lock
from awere.lock.planning import lock_spec, plan
from awere.lock.runspec import RunSpec
from awere.network import broker
from awere.network.table import from_lock
from tests.support.lock_fixtures import (
    SPEC_SUPPORT,
    instance,
    lock_as_version,
    manifest,
    run_spec,
    stub_resolver,
)
from tests.unit.test_network_wire import connect
from tests.unit.test_planning_network import (
    KEY_NEED,
    POLICY,
    codes,
    found,
    keyed,
    mediated,
    real,
)

PIN = {"address": "127.0.0.1", "port": 8000}


def bound_plan(
    *,
    bindings: Any = None,
    listed: Any = None,
    names: Any = None,
    routes: Any = None,
    identities: Any = None,
    grants: Any = None,
    optional: bool = False,
    credentialed: bool = True,
    group: bool = False,
) -> Any:
    need = {"name": "provider", "bound": True, "optional": optional}
    if credentialed:
        need["credentials"] = [KEY_NEED]
    declared = Manifest.from_document(manifest(version=1, network=names or [need]))
    resolver = stub_resolver(a=manifest(version=1, network=names or [need]))
    use = instance(
        "a",
        network=["api.example.org"] if listed is None else listed,
        network_bindings={"provider": "api.example.org"}
        if bindings is None
        else bindings,
        credentials=({"api": "key"} if credentialed else {})
        if grants is None
        else grants,
    )
    extra: dict[str, Any] = {}
    instances = {"x": use}
    if group:
        extra["dynamic_instances"] = [
            {
                "id": "workers",
                "component": "a",
                "connections": [],
                "max_instances": 2,
                "managers": ["x"],
                **{
                    k: v
                    for k, v in use.items()
                    if k in ("network", "network_bindings", "credentials")
                },
            }
        ]
        # The manager needs no route; use an optional need for it instead.
        resolver = stub_resolver(
            a=manifest(version=1, network=[{**need, "optional": True}])
        )
        instances = {"x": instance("a")}
    document: Any = run_spec(
        instances,
        version=1,
        network={
            "routes": routes
            if routes is not None
            else {
                "api.example.org": real(
                    **({"credentials": ["key"], **POLICY} if credentialed else {})
                )
            }
        },
        credential_identities=({"key": mediated()} if credentialed else {})
        if identities is None
        else identities,
        **extra,
    )
    result = plan(
        RunSpec.from_document(document),
        resolver,
        support=SPEC_SUPPORT,
        seed_source=lambda: 7,
    )
    return result, declared, resolver


@pytest.mark.parametrize("bad", ["api.example.org", "*", "", "1provider", "é"])
def test_bound_manifest_names_are_names(bad: str) -> None:
    with pytest.raises(DeclarationError) as raised:
        Manifest.from_document(
            manifest(version=1, network=[{"name": bad, "bound": True}])
        )
    assert raised.value.pointer == "/network/0/name"


def test_manifest_bound_names_stay_unique() -> None:
    declaration = {"name": "provider", "bound": True}
    read = Manifest.from_document(manifest(version=1, network=[declaration]))
    assert read.network[0].bound and read.to_document()["network"] == [declaration]
    with pytest.raises(DeclarationError):
        Manifest.from_document(
            manifest(version=1, network=[declaration, {"name": "provider"}])
        )


@pytest.mark.parametrize("bindings", [[], {"a.test": "a.test"}, {"provider": 5}])
def test_binding_shape_is_strict(bindings: Any) -> None:
    with pytest.raises(DeclarationError):
        RunSpec.from_document(
            run_spec({"x": instance("a", network_bindings=bindings)}, version=1)
        )


@pytest.mark.parametrize(
    "pin",
    [
        {},
        {"address": "::1"},
        {**PIN, "extra": 1},
        {**PIN, "port": True},
        {**PIN, "port": 0},
        {**PIN, "port": 65536},
        {**PIN, "address": 1},
    ],
)
def test_pin_shape_is_strict(pin: Any) -> None:
    with pytest.raises(DeclarationError):
        RunSpec.from_document(
            run_spec({}, version=1, network={"routes": {"a.test": real(pin=pin)}})
        )


def test_bound_name_plans_locks_replans_and_grants_by_route_key() -> None:
    result, declared, resolver = bound_plan(
        routes={"api.example.org": real(pin=PIN, credentials=["key"], **POLICY)}
    )
    assert result.ok, result.refusals
    lock = result.lock
    assert lock is not None
    assert lock.to_document()["version"] == 1
    assert lock.instances["x"].network_bindings == {"provider": "api.example.org"}
    assert [(n.name, n.route) for n in result.network] == [
        ("provider", "api.example.org")
    ]
    table = route_table(lock, {lock.instances["x"].component.manifest: declared})
    assert table is not None
    grant = table.grant("x", table.routes[0].index)
    assert grant is not None and grant.identities == ("key",)
    assert table.routes[0].address == ("127.0.0.1", 8000)
    assert Lock.from_document(lock.to_document()) == lock
    replanned = plan(lock_spec(lock), resolver, support=SPEC_SUPPORT)
    assert replanned.ok, replanned.refusals
    assert replanned.lock == lock
    invalid: Any = lock.to_document()
    invalid["instances"]["x"]["network_bindings"]["provider"] = "other.test"
    with pytest.raises(DeclarationError) as raised:
        Lock.from_document(invalid)
    assert raised.value.pointer == "/instances/x/network_bindings/provider"
    from awere.cli.run_commands import network_lines

    assert "pin 127.0.0.1:8000" in network_lines(result)[0]


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"bindings": {"unknown": "api.example.org"}}, "network_name_undeclared"),
        ({"bindings": {}}, "network_need_unrouted"),
        ({"bindings": {"provider": "*"}, "listed": ["*"]}, "network_binding_invalid"),
        ({"bindings": {"provider": "other.test"}}, "network_binding_invalid"),
        (
            {"bindings": {"provider": "other.test"}, "listed": ["other.test"]},
            "network_need_unrouted",
        ),
        (
            {"routes": {"api.example.org": real(credentials=[], **POLICY)}},
            "credential_grant_mismatch",
        ),
        (
            {"identities": {"key": mediated(scope="wrong.test/v1/")}},
            "credential_grant_mismatch",
        ),
    ],
)
def test_bound_name_planning_refusals(kwargs: dict[str, Any], code: str) -> None:
    result, _, _ = bound_plan(**kwargs)
    assert code in codes(result)
    for refusal in found(result, code):
        assert refusal.refusal_class is (
            RefusalClass.ENGINEERING
            if code == "network_need_unrouted"
            else RefusalClass.VALIDITY
        )


def test_optional_unbound_need_is_absent_and_star_meets_keyless_bound_need() -> None:
    optional, _, _ = bound_plan(bindings={}, listed=[], optional=True, grants={})
    assert optional.ok, optional.refusals
    assert optional.network[0].route is None
    star, _, _ = bound_plan(
        bindings={},
        listed=["*"],
        credentialed=False,
        routes={"*": {"target": "deny"}},
        names=[{"name": "provider", "bound": True}, {"name": "*"}],
    )
    assert star.ok, star.refusals
    assert star.network[0].route == "*"


def test_host_and_bound_needs_on_one_route_keep_identities_and_share_position() -> None:
    other = {**KEY_NEED, "name": "other", "placeholder": {"environment": "OTHER"}}
    names = [
        {"name": "api.example.org", "credentials": [KEY_NEED]},
        {"name": "provider", "bound": True, "credentials": [other]},
    ]
    arguments: dict[str, Any] = dict(
        names=names,
        grants={"api": "key", "other": "spare"},
        identities={"key": mediated(), "spare": mediated(placeholder="sk-2")},
        routes={"api.example.org": real(credentials=["key", "spare"], **POLICY)},
    )
    result, declared, _ = bound_plan(**arguments)
    assert result.ok, result.refusals
    lock = result.lock
    assert lock is not None
    table = route_table(lock, {lock.instances["x"].component.manifest: declared})
    assert table is not None
    grant = table.grant("x", table.routes[0].index)
    assert grant is not None and grant.identities == ("key", "spare")
    names[1]["credentials"] = [{**other, "position": {"query": "key"}}]
    invalid, _, _ = bound_plan(**arguments)
    assert "route_credential_positions_differ" in codes(invalid)


def test_dynamic_groups_keep_bindings_in_lock_and_replan() -> None:
    result, _, resolver = bound_plan(group=True)
    assert result.ok, result.refusals
    lock = result.lock
    assert lock is not None
    assert lock.dynamic_instances[0].network_bindings == {"provider": "api.example.org"}
    assert Lock.from_document(lock.to_document()) == lock
    assert plan(lock_spec(lock), resolver, support=SPEC_SUPPORT).lock == lock


def test_current_lock_is_read_and_the_v060_lock_is_refused() -> None:
    lock = keyed().lock
    assert lock is not None
    assert lock.to_document()["version"] == 1
    with pytest.raises(DeclarationError, match="reads version 1"):
        Lock.from_document(lock_as_version(lock.to_document(), 2))


@pytest.mark.parametrize(
    "key,changes",
    [
        ("*", {}),
        ("127.0.0.1", {}),
        ("10.0.0.1", {}),
        ("a.test", {"private": True}),
        ("a.test", {"target": "deny"}),
        ("a.test", {"target": {"package": "site"}}),
        *[
            ("a.test", {"pin": {**PIN, "address": address}})
            for address in [
                "8.8.8.8",
                "10.0.0.1",
                "0.0.0.0",
                "localhost",
                "127.000.0.1",
                "0:0:0:0:0:0:0:1",
                "::ffff:127.0.0.1",
            ]
        ],
        ("a.test", {"pin": {**PIN, "port": 18080}}),
        ("a.test", {"pin": {**PIN, "port": 18081}}),
    ],
)
def test_invalid_pins_are_validity_refusals(key: str, changes: dict[str, Any]) -> None:
    routes = (
        {key: real(scheme="http", pin=PIN, **changes)}
        if "pin" not in changes
        else {key: real(scheme="http", **changes)}
    )
    routes["other.test"] = {"target": "deny", "base": {"port": 18081}}
    result, _, _ = bound_plan(
        credentialed=False, listed=[key], bindings={"provider": key}, routes=routes
    )
    assert "route_pin_invalid" in codes(result)
    assert found(result, "route_pin_invalid")[0].refusal_class is RefusalClass.VALIDITY


@pytest.mark.parametrize("address", ["127.0.0.1", "127.2.3.4", "::1"])
def test_pins_need_no_resolver_use_pin_ports_and_test_pins_override(
    address: str,
) -> None:
    result, _, _ = bound_plan(
        credentialed=False,
        routes={
            "api.example.org": real(scheme="http", pin={**PIN, "address": address})
        },
    )
    assert result.ok, result.refusals
    assert result.lock is not None
    table = from_lock(result.lock.network, {"x": ["api.example.org"]})
    assert not table.resolves() and 8000 in table.ports()
    assert table.routes[0].authority == ("http", "api.example.org", 80)
    assert table.routes[0].address == (address, 8000)
    overridden = from_lock(
        result.lock.network,
        {"x": ["api.example.org"]},
        {"api.example.org": ("127.0.0.1", 9000)},
    )
    assert overridden.routes[0].address == ("127.0.0.1", 9000)
    assert 9000 in overridden.ports() and 8000 not in overridden.ports()
    read = Lock.from_document(result.lock.to_document())
    assert read == result.lock


def test_http_pin_cannot_take_a_credential_and_https_still_needs_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _, _ = bound_plan(
        routes={
            "api.example.org": real(
                scheme="http", pin=PIN, credentials=["key"], **POLICY
            )
        }
    )
    assert "credential_without_tls" in codes(result)
    monkeypatch.setattr("awere.lock.network_checks.tls_available", lambda: False)
    result, _, _ = bound_plan(
        routes={"api.example.org": real(pin=PIN, credentials=["key"], **POLICY)}
    )
    assert "network_tls_unavailable" in codes(result)


def test_broker_refuses_non_loopback_pins() -> None:
    table = from_lock({"routes": {"a.test": real(pin=PIN)}}, {"x": ["a.test"]})
    route = table.routes[0]
    for address in ["8.8.8.8", "10.0.0.1", "::ffff:127.0.0.1", "localhost"]:
        changed = dataclasses.replace(
            table, routes=(dataclasses.replace(route, address=(address, 8000)),)
        )
        assert (
            broker.check(changed, connect(route.index, "a.test"), False)
            == "address_refused"
        )


def test_loopback_tag_and_real_route_preset() -> None:
    from awere.lock.tags import presets

    result = presets({"a.test": real(pin=PIN)}, {"x": ["a.test"]}, {})
    preset, tags = result["x"]
    assert preset == "web"
    assert {"tag": "outside_help_possible"} in tags
    assert {"tag": "loopback_network_route", "route": "a.test", **PIN} in tags


def test_debug_listener_retries_excluded_pin_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Listener:
        closed = False

        def __init__(self, port: int):
            self.port = port

        def getsockname(self) -> tuple[str, int]:
            return "127.0.0.1", self.port

        def close(self) -> None:
            self.closed = True

    excluded, accepted = Listener(8000), Listener(9000)

    def create(address: Any) -> Any:
        assert address == ("127.0.0.1", 0)
        if not seen:
            seen.append(excluded)
            return excluded
        assert not excluded.closed  # keep the port occupied until we find another
        return accepted

    seen: list[Listener] = []
    monkeypatch.setattr("awere.launch.local.socket.create_server", create)
    assert _debug_listener((8000,)) is accepted
    assert excluded.closed and not accepted.closed


def test_schemas_match_the_bound_manifest_spec_and_current_lock() -> None:
    from awere.base.schema import validate
    from tests.support.format_schemas import schema_of

    document: Any = manifest(
        version=1,
        network=[{"name": "provider", "bound": True}],
        data={"files": {"mount": "files", "mode": "ro"}},
        credentials=[
            {
                "name": "signing",
                "use": "request_signature",
                "scope": {"service": "test"},
            }
        ],
        annotations={"example.org/test": {"value": 1}},
    )
    declared = Manifest.from_document(document)
    validate(schema_of("manifest", 1), document)
    written: Any = declared.to_document()
    validate(schema_of("manifest", 1), written)
    spec_document = run_spec(
        {
            "x": instance(
                "a", network=["a.test"], network_bindings={"provider": "a.test"}
            )
        },
        version=1,
        network={"routes": {"a.test": real(pin=PIN)}},
    )
    RunSpec.from_document(spec_document)
    validate(schema_of("run-spec", 1), spec_document)
    result, _, _ = bound_plan(
        routes={"api.example.org": real(pin=PIN, credentials=["key"], **POLICY)}
    )
    assert result.lock is not None
    validate(schema_of("lock", 1), result.lock.to_document())


def test_manifest_writer_uses_the_current_version() -> None:
    from awere.base.lock.manifest import NetworkNeedDecl

    ordinary = Manifest.from_document(manifest(version=1))
    constructed = dataclasses.replace(
        ordinary, network=(NetworkNeedDecl("provider", bound=True),)
    )
    assert constructed.to_document()["version"] == 1
    assert ordinary.to_document()["version"] == 1


@pytest.mark.parametrize("group", [False, True])
def test_current_lock_requires_binding_maps(group: bool) -> None:
    result, _, _ = bound_plan(group=group)
    assert result.lock is not None
    document: Any = result.lock.to_document()
    owner = document["dynamic_instances"][0] if group else document["instances"]["x"]
    del owner["network_bindings"]
    with pytest.raises(DeclarationError) as caught:
        Lock.from_document(document)
    assert caught.value.pointer.endswith("/network_bindings")


def test_missing_bound_name_refusal_points_to_network_bindings() -> None:
    result, _, _ = bound_plan(bindings={})
    refusal = found(result, "network_need_unrouted")[0]
    assert "network_bindings" in refusal.why
    assert "network_bindings: {provider: ROUTE}" in refusal.fix


@pytest.mark.parametrize("group", [False, True])
def test_debug_records_route_tags_and_unconfined_mediator(
    tmp_path: Any, group: bool
) -> None:
    from awere.sandbox.planning import SandboxRequest, plan_containment

    result, declared, _ = bound_plan(
        credentialed=False,
        group=group,
        routes={"api.example.org": real(pin=PIN)},
    )
    assert result.lock is not None, result.refusals
    lock = result.lock
    contained = plan_containment(
        lock,
        {lock.instances["x"].component.manifest: declared},
        SandboxRequest(),
        tmp_path,
        backends=(),
    )
    owner = "workers" if group else "x"
    entries: Any = contained.document["instances"]
    entry = entries[owner]
    assert entry["level"] == "debug"
    assert entry["preset"] == "web"
    assert {
        "tag": "loopback_network_route",
        "route": "api.example.org",
        **PIN,
    } in entry["tags"]
    assert {"tag": "outside_help_possible"} in entry["tags"]
    assert {
        "loopback_network_route",
        "outside_help_possible",
        "mediator_unconfined",
    } <= set(contained.tags)


def test_debug_records_private_and_covert_route_tags(tmp_path: Any) -> None:
    from awere.sandbox.planning import SandboxRequest, plan_containment

    declared = manifest(version=1, network=[{"name": "10.0.0.1"}])
    uses = {n: instance("a", network=["10.0.0.1"]) for n in ("x", "y")}
    result = plan(
        RunSpec.from_document(
            run_spec(uses, network={"routes": {"10.0.0.1": real(private=True)}})
        ),
        stub_resolver(a=declared),
        support=SPEC_SUPPORT,
        seed_source=lambda: 7,
    )
    assert result.lock is not None, result.refusals
    contained = plan_containment(
        result.lock,
        {
            result.lock.instances["x"].component.manifest: Manifest.from_document(
                declared
            )
        },
        SandboxRequest(),
        tmp_path,
        backends=(),
    )
    assert {
        "private_network_route",
        "outside_help_possible",
        "inter_component_covert_channel_possible",
        "mediator_unconfined",
    } <= set(contained.tags)
