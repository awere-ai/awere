"""The network at planning (S9 9.6.2, 9.8): names, needs, credentials and routes; the
route members that the readers check; the list of `awere run --plan`; the delivery of
placeholders by the launcher."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from awere import runs
from awere.attempt.netrecovery import absent_identities
from awere.base.canonical import JsonValue
from awere.base.lock.credentials import CredentialIdentity
from awere.base.lock.manifest import Manifest
from awere.base.lock.reading import DeclarationError
from awere.base.refusal import RefusalClass, Refused
from awere.cli.run_commands import network_lines
from awere.launch.interface import LaunchSpec
from awere.launch.local import LocalProcessLauncher, write_placeholder
from awere.localrun.credentials import check_credential_overrides, credential_values
from awere.localrun.hosts import placeholders, plaintext_grants
from awere.lock.lock import Lock
from awere.lock.planning import PlanResult, plan
from awere.lock.runspec import MAX_BODY, RunSpec
from tests.support.lock_fixtures import (
    SPEC_SUPPORT,
    StubResolver,
    instance,
    manifest,
    run_spec,
    stub_resolver,
)
from tests.unit.test_launch import bootstrap, host_script, make_package, spec_for

SOURCE_ID = "20261023T220658-k3v9q2m7-baseline"

VALIDITY = RefusalClass.VALIDITY
ENGINEERING = RefusalClass.ENGINEERING
BEARER = {"header": "authorization", "prefix": "Bearer "}
KEY_NEED: dict[str, JsonValue] = {
    "name": "api",
    "position": BEARER,
    "placeholder": {"environment": "API_KEY"},
}
POLICY: dict[str, JsonValue] = {
    "methods": ["POST"],
    "paths": ["/v1/chat"],
    "query": [],
    "request_headers": ["content-type"],
    "response_headers": ["content-type"],
}
"""The policy of a credentialed route, every list stated."""


def real(**members: JsonValue) -> dict[str, JsonValue]:
    """A `real` route with every member that item 5 of S9 9.6.2 requires."""
    return {
        "target": "real",
        "duration_source": {"kind": "measured"},
        "timeout": "30",
        "limits": {"requests": "none", "bytes": "none"},
        "side_effects": False,
        **members,
    }


def mediated(scope: str = "api.example.org/v1/", placeholder: str = "sk-1") -> Any:
    return {"use": "mediated", "scope": scope, "placeholder": placeholder}


def component(*names: dict[str, JsonValue], **fields: Any) -> dict[str, JsonValue]:
    return manifest(version=1, network=list(names), **fields)


def planned(
    instances: dict[str, dict[str, JsonValue]],
    resolver: StubResolver,
    **extra: Any,
) -> PlanResult:
    spec = RunSpec.from_document(run_spec(instances, **extra))
    return plan(spec, resolver, support=SPEC_SUPPORT, seed_source=lambda: 7)


def codes(result: PlanResult) -> set[str]:
    return {refusal.code for refusal in result.refusals}


def found(result: PlanResult, code: str) -> list[Any]:
    return [refusal for refusal in result.refusals if refusal.code == code]


def keyed(
    *needs: Any,
    route: dict[str, JsonValue] | None = None,
    identities: dict[str, Any] | None = None,
    grants: dict[str, str] | None = None,
    listed: tuple[str, ...] = ("api.example.org",),
    **fields: Any,
) -> PlanResult:
    """An instance `x` whose component needs `api.example.org` with `needs`, routed by
    `route` (by default a credentialed route of the identity `key`)."""
    resolver = stub_resolver(
        a=component(
            {"name": "api.example.org", "credentials": list(needs or [KEY_NEED])}
        )
    )
    return planned(
        {
            "x": instance(
                "a",
                network=list(listed),
                credentials=grants if grants is not None else {"api": "key"},
                **fields,
            )
        },
        resolver,
        network={
            "routes": {
                "api.example.org": route
                if route is not None
                else real(credentials=["key"], **POLICY)
            }
        },
        credential_identities=identities
        if identities is not None
        else {"key": mediated()},
    )


# Names and needs ---------------------------------------------------------------------------


def test_a_manifest_with_network_names_plans_when_nothing_routes_its_optional_names() -> (
    None
):
    """An optional name with no route is absent,
    with no grant, and `awere run --plan` lists it."""
    resolver = stub_resolver(
        a=component(
            {"name": "api.example.org", "optional": True, "credentials": [KEY_NEED]},
            {"name": "*", "optional": True},
        )
    )
    result = planned({"x": instance("a")}, resolver)
    assert result.ok, [str(r) for r in result.refusals]
    assert [(n.use, n.name, n.optional, n.route, n.target) for n in result.network] == [
        ("instance x", "api.example.org", True, None, None),
        ("instance x", "*", True, None, None),
    ]
    ((need, identity),) = result.network[0].needs
    assert (need.need, identity, dict(need.position)) == ("api", None, BEARER)
    # A grant to a need on a name that nothing routes is a grant without a need.
    granted = planned(
        {"x": instance("a", credentials={"api": "key"})},
        resolver,
        credential_identities={"key": mediated()},
    )
    assert "credential_need_not_declared" in codes(granted)


def test_a_required_name_without_a_route_is_refused() -> None:
    resolver = stub_resolver(
        a=component(
            {"name": "mail.example.test"},
            {"name": "api.example.org", "credentials": [KEY_NEED]},
        )
    )
    result = planned({"x": instance("a")}, resolver)
    refused = found(result, "network_need_unrouted")
    assert [r.stopped for r in refused] == [
        "instance x network mail.example.test",
        "instance x network api.example.org",
    ]
    assert {r.refusal_class for r in refused} == {ENGINEERING}


def test_star_meets_a_required_name_without_a_credential_only() -> None:
    resolver = stub_resolver(
        a=component(
            {"name": "mail.example.test"},
            {"name": "api.example.org", "credentials": [KEY_NEED]},
            {"name": "*"},
        )
    )
    result = planned(
        {"x": instance("a", network=["*"])},
        resolver,
        network={"routes": {"*": {"target": "deny"}}},
    )
    assert [r.stopped for r in found(result, "network_need_unrouted")] == [
        "instance x network api.example.org"
    ]
    assert not found(result, "feature_not_built")  # routes are built


def test_an_instance_lists_only_names_that_its_manifest_declares() -> None:
    resolver = stub_resolver(
        a=component({"name": "docs.example.org"}),
        b=component({"name": "*"}),
    )
    network = {
        "routes": {
            "docs.example.org": {"target": "deny"},
            "other.example.org": {"target": "deny"},
        }
    }
    result = planned(
        {
            "x": instance("a", network=["docs.example.org", "other.example.org"]),
            "y": instance("b", network=["other.example.org"]),
        },
        resolver,
        network=network,
    )
    refused = found(result, "network_name_undeclared")
    assert [r.stopped for r in refused] == ["instance x network other.example.org"]
    assert refused[0].refusal_class is VALIDITY


def test_network_on_a_real_component_is_refused() -> None:
    resolver = stub_resolver(a=component({"name": "*"}, driving="real"))
    result = planned(
        {"x": instance("a", network=["*"])},
        resolver,
        network={"routes": {"*": {"target": "deny"}}},
        options={"clock": {"kind": "real_time"}},
    )
    assert [r.stopped for r in found(result, "network_on_real_component")] == [
        "instance x network"
    ]


def test_a_dynamic_group_is_checked_like_an_instance() -> None:
    resolver = stub_resolver(
        w=manifest(version=1), m=component({"name": "mail.example.test"})
    )
    result = planned(
        {"w": instance("w")},
        resolver,
        dynamic_instances=[
            {
                "id": "crowd",
                "component": "m",
                "connections": [{"from": "instance.out", "to": "w.in"}],
                "max_instances": 2,
                "managers": ["w"],
            }
        ],
    )
    assert [r.stopped for r in found(result, "network_need_unrouted")] == [
        "group crowd network mail.example.test"
    ]


# Grants on a routed name -------------------------------------------------------------------


def test_a_need_on_a_routed_name_takes_the_grant_codes() -> None:
    assert "credential_grant_missing" in codes(keyed(grants={}))
    assert "credential_id_unknown" in codes(keyed(grants={"api": "ghost"}))
    plaintext = {"use": "insecure_plaintext", "scope": "api.example.org/v1/"}
    mismatched = keyed(
        identities={"key": mediated(), "plain": plaintext}, grants={"api": "plain"}
    )
    assert [r.why for r in found(mismatched, "credential_grant_mismatch")] == [
        "a need on a network name takes the use mediated"
    ]
    other = keyed(
        identities={"key": mediated(), "spare": mediated(placeholder="sk-2")},
        grants={"api": "spare"},
    )
    assert [r.why for r in found(other, "credential_grant_mismatch")] == [
        "the route api.example.org does not name the identity"
    ]
    good = keyed()
    assert codes(good) == set(), [str(r) for r in good.refusals]
    (name,) = good.network
    assert (name.route, name.target) == ("api.example.org", "real")
    assert [(need.need, identity) for need, identity in name.needs] == [("api", "key")]


def test_a_grant_on_a_name_that_only_star_reaches_is_a_credential_on_wildcard() -> None:
    resolver = stub_resolver(
        a=component(
            {"name": "api.example.org", "optional": True, "credentials": [KEY_NEED]},
            {"name": "*"},
        )
    )
    result = planned(
        {"x": instance("a", network=["*"], credentials={"api": "key"})},
        resolver,
        network={"routes": {"*": {"target": "deny"}}},
        credential_identities={"key": mediated()},
    )
    assert [r.stopped for r in found(result, "credential_on_wildcard")] == [
        "credential grant x.api"
    ]
    assert "credential_need_not_declared" not in codes(result)


def test_the_grants_of_one_instance_on_a_route_share_one_position() -> None:
    second = {
        "name": "other",
        "position": {"query": "key"},
        "placeholder": {"file": "secrets/key"},
    }
    result = keyed(
        KEY_NEED,
        second,
        route=real(credentials=["key", "spare"], **POLICY),
        identities={"key": mediated(), "spare": mediated(placeholder="sk-2")},
        grants={"api": "key", "other": "spare"},
    )
    assert [r.stopped for r in found(result, "route_credential_positions_differ")] == [
        "instance x network api.example.org"
    ]
    alone = keyed(
        KEY_NEED,
        second,
        route=real(credentials=["key", "spare"], **POLICY),
        identities={"key": mediated(), "spare": mediated(placeholder="sk-2")},
        grants={"api": "key", "other": "spare"},
        listed=(),
    )
    assert "route_credential_positions_differ" not in codes(alone)


def test_the_launch_environment_does_not_set_the_variable_of_a_placeholder() -> None:
    result = keyed(launch={"launcher": "local", "environment": {"API_KEY": "mine"}})
    refused = found(result, "placeholder_variable_taken")
    assert [r.stopped for r in refused] == ["the launch environment of instance x"]
    assert refused[0].refusal_class is VALIDITY


def test_the_plaintext_allowance_ignores_network_grants() -> None:
    result = keyed(allow_insecure_credentials=False)
    assert "credential_plaintext_not_allowed" not in codes(result)


# What a route holds ------------------------------------------------------------------------


def test_an_https_route_is_refused_without_the_cryptography_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S9 9.7.6: the certificate work needs `cryptography`; base routes and http routes
    do not (an http route is the one that stays)."""
    monkeypatch.setattr("awere.lock.network_checks.tls_available", lambda: False)
    routes = {
        "api.example.org": real(**POLICY),
        "plain.example.org": real(scheme="http", port=8080, **POLICY),
    }
    result = planned(
        {"x": instance("a")},
        stub_resolver(a=manifest(version=1)),
        network={"routes": routes},
    )
    (refusal,) = found(result, "network_tls_unavailable")
    assert refusal.stopped == "route api.example.org"
    assert refusal.refusal_class is ENGINEERING
    monkeypatch.setattr("awere.lock.network_checks.tls_available", lambda: True)
    again = planned(
        {"x": instance("a")},
        stub_resolver(a=manifest(version=1)),
        network={"routes": routes},
    )
    assert not found(again, "network_tls_unavailable")


def test_credentials_on_star_on_a_package_and_without_tls_are_refused() -> None:
    star = {"*": real(credentials=["key"], substitutions=[], **POLICY)}
    package = {
        "mail.test": {
            "target": {"package": "mail"},
            "credentials": ["key"],
            "duration_source": {"kind": "measured"},
            "timeout": "30",
            "limits": {"requests": "none", "bytes": "none"},
        }
    }
    plain = {
        "api.example.org": real(credentials=["key"], scheme="http", port=8080, **POLICY)
    }
    cases = [
        (star, "credential_on_wildcard", "route *"),
        (package, "credential_on_package", "route mail.test"),
        (plain, "credential_without_tls", "route api.example.org"),
    ]
    for routes, code, stopped in cases:
        result = planned(
            {"x": instance("a")},
            stub_resolver(a=manifest(version=1)),
            network={"routes": routes},
            credential_identities={"key": mediated(scope=f"{next(iter(routes))}/")},
        )
        assert [r.stopped for r in found(result, code)] == [stopped], code
        assert found(result, code)[0].refusal_class is VALIDITY


def test_a_substitution_on_star_and_a_field_rule_without_derived_are_refused() -> None:
    identities = {
        "customer": {"use": "substitution"},
        "ids": {"use": "substitution_key"},
    }
    rules: list[JsonValue] = [
        {"value": "customer", "placeholder": "cust-1"},
        {"field": "/id", "placeholder": "gen-1"},
        {"field": "/other", "derived": {"key": "ids", "prefix": "gen-"}},
    ]
    result = planned(
        {"x": instance("a")},
        stub_resolver(a=manifest(version=1)),
        network={"routes": {"*": real(substitutions=rules, **POLICY)}},
        credential_identities=identities,
    )
    assert [r.stopped for r in found(result, "substitution_on_wildcard")] == ["route *"]
    assert [r.stopped for r in found(result, "field_rule_not_derived")] == [
        "route * substitution 1"
    ]
    assert not found(result, "credential_grant_mismatch")
    wrong = planned(
        {"x": instance("a")},
        stub_resolver(a=manifest(version=1)),
        network={
            "routes": {
                "api.example.org": real(
                    substitutions=[
                        {"field": "/id", "derived": {"key": "customer", "prefix": ""}}
                    ],
                    **POLICY,
                )
            }
        },
        credential_identities=identities,
    )
    assert [r.why for r in found(wrong, "credential_grant_mismatch")] == [
        "the identity customer has not the use substitution_key"
    ]


def test_a_credentialed_route_states_its_policy_in_full() -> None:
    partial = {key: value for key, value in POLICY.items() if key != "query"}
    result = keyed(route=real(credentials=["key"], **partial))
    refused = found(result, "route_policy_incomplete")
    assert [r.stopped for r in refused] == ["route api.example.org"]
    assert "query" in refused[0].why
    rule = [{"field": "/id", "derived": {"key": "ids", "prefix": "gen-"}}]
    substituted = planned(
        {"x": instance("a")},
        stub_resolver(a=manifest(version=1)),
        network={"routes": {"api.example.org": real(substitutions=rule)}},
        credential_identities={"ids": {"use": "substitution_key"}},
    )
    assert "route_policy_incomplete" in codes(substituted)
    uncredentialed = planned(
        {"x": instance("a")},
        stub_resolver(a=manifest(version=1)),
        network={"routes": {"api.example.org": real()}},
    )
    assert "route_policy_incomplete" not in codes(uncredentialed)


@pytest.mark.parametrize(
    ("key", "private", "refused"),
    [
        ("10.20.0.5", True, False),
        ("172.16.3.4", True, False),
        ("192.168.1.1", True, False),
        ("fd12::5", True, False),
        ("8.8.8.8", True, True),
        ("127.0.0.1", True, True),
        ("169.254.169.254", True, True),
        ("fe80::1", True, True),
        ("fd00:ec2::254", True, True),
        ("::1", True, True),
        ("FD12::5", True, True),
        ("10.20.0.5", False, True),
        ("internal.example.org", True, True),
        ("internal.example.org", False, False),
    ],
)
def test_a_private_address_route(key: str, private: bool, refused: bool) -> None:
    result = planned(
        {"x": instance("a")},
        stub_resolver(a=manifest(version=1)),
        network={"routes": {key: {"target": "deny", "private": private}}},
    )
    assert bool(found(result, "route_address_refused")) is refused


def test_a_fixed_placeholder_is_unique_in_the_lock() -> None:
    result = planned(
        {"x": instance("a")},
        stub_resolver(a=manifest(version=1)),
        network={
            "routes": {
                "api.example.org": real(
                    substitutions=[{"value": "customer", "placeholder": "same"}],
                    **POLICY,
                )
            }
        },
        credential_identities={
            "key": mediated(placeholder="same"),
            "spare": mediated(placeholder="other"),
            "customer": {"use": "substitution"},
        },
    )
    assert [r.stopped for r in found(result, "placeholder_not_unique")] == [
        "the placeholders of customer, key"
    ]


@pytest.mark.parametrize(
    ("scope", "paths", "problem"),
    [
        ("api.example.org/v1/", ["/v1/chat"], None),
        ("api.example.org/v1", ["/v1"], None),
        ("api.example.org/v1", ["/v1/chat"], None),
        ("api.example.org/v1", ["/v10/chat"], "lies outside the scope"),
        ("API.example.org./", ["/v1/chat"], None),
        ("api.example.org", ["/v1/chat"], None),
        ("other.example.org/v1/", ["/v1/chat"], "outside the scope host"),
        ("api.example.org/v2/", ["/v1/chat"], "lies outside the scope"),
    ],
)
def test_the_route_name_and_paths_lie_below_each_scope(
    scope: str, paths: list[JsonValue], problem: str | None
) -> None:
    policy = {**POLICY, "paths": paths}
    result = keyed(
        route=real(credentials=["key"], **policy),
        identities={"key": mediated(scope=scope)},
    )
    mismatched = [r.why for r in found(result, "credential_grant_mismatch")]
    if problem is None:
        assert mismatched == []
    else:
        assert len(mismatched) == 1 and problem in mismatched[0]


def test_routes_to_real_and_recordings_plan_and_packages_need_their_pool() -> None:
    """A selected package is read from the pool by
    digest, which a resolver without one cannot give."""
    result = planned(
        {"x": instance("a")},
        stub_resolver(a=manifest(version=1)),
        credential_identities={"key": mediated()},
    )
    assert not found(result, "feature_not_built")
    later = planned(
        {"x": instance("a")},
        stub_resolver(a=manifest(version=1)),
        network={
            "packages": {"mail": {"package": "sha256:" + "1" * 64}},
            "routes": {
                "site.test": {
                    "target": {"recording": {"run": SOURCE_ID}},
                    "duration_source": {"kind": "measured"},
                }
            },
        },
    )
    assert not found(later, "feature_not_built")
    assert [r.stopped for r in found(later, "component_not_found")] == [
        "network package mail"
    ]


SITE = "sha256:" + "5" * 64


def site_manifest(**members: Any) -> dict[str, JsonValue]:
    return {
        "format": "awere.network-package",
        "version": 1,
        "package": "example/site",
        "image": {"digest": "sha256:" + "6" * 64},
        "names": ["site.test", "www.site.test"],
        "network": [{"name": "api.test"}],
        "ports": [
            {"port": 8080, "protocol": "http"},
            {"port": 2525, "protocol": "smtp"},
        ],
        "start": ["bin/serve"],
        "readiness": {"port": 8080, "path": "/healthz", "timeout": "30"},
        "keep": ["data"],
        "concurrency": 2,
        **members,
    }


@dataclasses.dataclass
class _PackageResolver(StubResolver):
    document: dict[str, JsonValue] = dataclasses.field(default_factory=dict)

    def network_package(self, digest: str) -> JsonValue:
        assert digest == SITE
        return self.document


def site_resolver(document: dict[str, JsonValue]) -> _PackageResolver:
    base = stub_resolver(a=manifest(version=1))
    return _PackageResolver(base.components, base.schemas, document)


def package_route(**members: Any) -> dict[str, JsonValue]:
    return {
        "target": {"package": "site"},
        "scheme": "http",
        "duration_source": {"kind": "measured"},
        "timeout": "30",
        "limits": {"requests": "none", "bytes": "none"},
        **members,
    }


def test_a_package_claims_its_names_each_with_a_route_to_it_and_once() -> None:
    routes = {"site.test": package_route(), "www.site.test": package_route()}
    selection: dict[str, JsonValue] = {"package": SITE}
    resolver = site_resolver(site_manifest())
    ok = planned(
        {"x": instance("a")},
        resolver,
        network={"packages": {"site": selection}, "routes": routes},
    )
    assert not ok.refusals, ok.refusals
    unrouted = planned(
        {"x": instance("a")},
        resolver,
        network={
            "packages": {"site": selection},
            "routes": {"site.test": routes["site.test"]},
        },
    )
    assert [r.stopped for r in found(unrouted, "network_need_unrouted")] == [
        "network package site names www.site.test"
    ]
    narrowed = planned(
        {"x": instance("a")},
        resolver,
        network={
            "packages": {"site": {**selection, "names": ["site.test", "other.test"]}},
            "routes": {"site.test": routes["site.test"]},
        },
    )
    assert codes(narrowed) == {"network_name_undeclared"}
    twice = planned(
        {"x": instance("a")},
        resolver,
        network={
            "packages": {"site": selection},
            "routes": {
                **routes,
                "www.site.test": {**package_route(), "target": "deny"},
            },
        },
    )
    assert [r.stopped for r in found(twice, "network_name_claimed_twice")] == [
        "network package site names www.site.test"
    ]


def test_a_package_route_reaches_an_http_port_and_a_package_lists_plain_routes() -> (
    None
):
    resolver = site_resolver(site_manifest())
    routes: dict[str, JsonValue] = {
        "site.test": package_route(port=2525),
        "www.site.test": package_route(),
        "api.test": {
            "target": "real",
            "timeout": "30",
            "limits": {"requests": "none", "bytes": "none"},
            "side_effects": False,
            "credentials": ["key"],
        },
    }
    result = planned(
        {"x": instance("a")},
        resolver,
        credential_identities={"key": mediated()},
        network={
            "packages": {
                "site": {"package": SITE, "network": ["api.test", "other.test"]}
            },
            "routes": routes,
        },
    )
    assert {(r.code, r.stopped) for r in result.refusals} >= {
        ("network_protocol_unsupported", "route site.test"),
        ("credential_on_package", "network package site network api.test"),
        ("network_name_undeclared", "network package site network other.test"),
        ("network_need_unrouted", "network package site network other.test"),
    }
    assert found(result, "network_protocol_unsupported")[0].refusal_class is ENGINEERING


# Reading -----------------------------------------------------------------------------------


def _read(
    routes: Any,
    listed: tuple[str, ...] = (),
    packages: Any = None,
    **extra: Any,
) -> RunSpec:
    network: dict[str, JsonValue] = {"routes": routes}
    if packages is not None:
        network["packages"] = packages
    return RunSpec.from_document(
        run_spec({"x": instance("a", network=list(listed))}, network=network, **extra)
    )


def test_max_body_is_a_positive_byte_count_with_a_default_of_64_mib() -> None:
    assert MAX_BODY == 67108864
    spec = _read({"a.test": real(max_body=1024)})
    routes: Any = spec.network["routes"]
    assert routes["a.test"]["max_body"] == 1024
    for bad in (0, "1024", 1.5, True):
        with pytest.raises(DeclarationError) as raised:
            _read({"a.test": real(max_body=bad)})
        assert raised.value.pointer == "/network/routes/a.test/max_body"


def test_a_route_states_the_members_of_its_target() -> None:
    _read({"gone.test": {"target": "deny"}})
    for member in ("duration_source", "timeout", "limits", "side_effects"):
        route = {key: value for key, value in real().items() if key != member}
        with pytest.raises(DeclarationError) as raised:
            _read({"a.test": route}, ("a.test",))
        assert raised.value.pointer == f"/network/routes/a.test/{member}"
    recorded = {
        "target": {"recording": {"run": SOURCE_ID}},
        "duration_source": {"kind": "measured"},
    }
    _read({"r.test": recorded})
    # A route that only packages list needs no time of its own; listed by an
    # instance too, it does.
    untimed = {"p.test": {k: v for k, v in real().items() if k != "duration_source"}}
    mail = {"mail": {"package": "sha256:" + "1" * 64, "network": ["p.test"]}}
    _read(untimed, packages=mail)
    with pytest.raises(DeclarationError):
        _read(untimed, ("p.test",), packages=mail)
    with pytest.raises(DeclarationError):
        _read({"t.test": {"target": "elsewhere"}})


@pytest.mark.parametrize("member", ["target/recording", "cache"])
@pytest.mark.parametrize("selector", ["baseline", SOURCE_ID[:20]])
def test_a_run_spec_requires_full_ids_for_reply_sources(
    member: str, selector: str
) -> None:
    if member == "cache":
        route = real(cache={"run": selector})
    else:
        route = {
            "target": {"recording": {"run": selector}},
            "duration_source": {"kind": "measured"},
        }
    document = run_spec({}, network={"routes": {"r.test": route}})
    with pytest.raises(Refused) as raised:
        runs.read_spec(document)
    refusal = raised.value.refusal
    assert refusal.code == "document_invalid"
    assert refusal.pointer == f"/network/routes/r.test/{member}/run"
    assert refusal.why == "expected a full run id"
    assert refusal.fix == "copy the full run id from `awere list runs`"


def test_a_mediated_identity_has_a_placeholder_and_no_other_use_has_one() -> None:
    with pytest.raises(DeclarationError) as raised:
        _read(
            {}, credential_identities={"key": {"use": "mediated", "scope": "a.test/"}}
        )
    assert raised.value.pointer == "/credential_identities/key/placeholder"
    plaintext = {"use": "insecure_plaintext", "scope": "a", "placeholder": "p"}
    with pytest.raises(DeclarationError):
        _read({}, credential_identities={"key": plaintext})


@pytest.mark.parametrize(
    "rule",
    [
        {"placeholder": "p"},
        {"value": "customer", "field": "/id", "placeholder": "p"},
        {"value": "customer"},
        {
            "value": "customer",
            "placeholder": "p",
            "derived": {"key": "k", "prefix": ""},
        },
        {"field": "/id", "derived": {"key": "k", "prefix": ""}, "request": []},
    ],
)
def test_a_substitution_is_by_value_or_by_field(rule: dict[str, JsonValue]) -> None:
    with pytest.raises(DeclarationError):
        _read({"a.test": real(substitutions=[rule])})


@pytest.mark.parametrize(
    "placeholder",
    [
        {"file": "/etc/key"},
        {"file": "../key"},
        {"file": "a//key"},
        {"environment": "A=B"},
        {"environment": ""},
    ],
)
def test_a_placeholder_is_a_variable_or_a_file_below_the_working_directory(
    placeholder: dict[str, JsonValue],
) -> None:
    need = {"name": "api", "position": {"query": "key"}, "placeholder": placeholder}
    with pytest.raises(DeclarationError):
        Manifest.from_document(component({"name": "a.test", "credentials": [need]}))


# The list of `awere run --plan` ------------------------------------------------------------------


def test_awere_plan_lists_name_route_target_need_position_and_placeholder() -> None:
    declared = keyed(
        KEY_NEED,
        {"name": "q", "position": {"query": "key"}, "placeholder": {"file": "k/q"}},
        route=real(credentials=["key"], **POLICY),
    ).network
    resolver = stub_resolver(a=component({"name": "docs.test", "optional": True}))
    lines = network_lines(_plan_of(declared)) + network_lines(
        _plan_of(planned({"y": instance("a")}, resolver).network)
    )
    assert lines == [
        "network instance x: api.example.org, route api.example.org to real",
        "network instance x: api.example.org need api: identity key, position header"
        " authorization after 'Bearer ', placeholder in environment API_KEY",
        "network instance x: api.example.org need q: no grant, position query key,"
        " placeholder in file k/q",
        "network instance y: docs.test (optional), no route",
    ]


def _plan_of(declared: Any) -> Any:
    return dataclasses.make_dataclass("P", [("network", tuple), ("lock", object)])(
        declared, None
    )


# Values and delivery -----------------------------------------------------------------------


def _lock_with(
    identities: dict[str, CredentialIdentity],
    grants: dict[str, str],
    network: dict[str, JsonValue] | None = None,
) -> Lock:
    lock = planned({"x": instance("a")}, stub_resolver(a=manifest())).lock
    assert lock is not None
    granted = dataclasses.replace(lock.instances["x"], credentials=grants)
    return dataclasses.replace(
        lock,
        credential_identities=identities,
        instances={"x": granted},
        network=network or {},
    )


def test_a_placeholder_or_prefix_that_holds_a_value_is_refused_when_values_are_read() -> (
    None
):
    lock = _lock_with(
        {"key": CredentialIdentity("mediated", "a.test/", placeholder="sk-alice-1")},
        {"api": "key"},
    )
    assert credential_values(lock, {"key": "bob"}) == {"key": "bob"}
    with pytest.raises(Refused) as raised:
        credential_values(lock, {"key": "alice"})
    (refusal,) = raised.value.refusals
    assert refusal.code == "placeholder_collision"
    assert refusal.refusal_class is VALIDITY
    assert "alice" not in str(refusal)
    with pytest.raises(Refused):
        credential_values(lock, {"key": "Bear"}, [("the prefix of api", "Bearer ")])


def test_the_identities_that_routes_name_are_supplied_like_credentials() -> None:
    rule = {"field": "/id", "derived": {"key": "ids", "prefix": "id-"}}
    lock = _lock_with(
        {"ids": CredentialIdentity("substitution_key")},
        {},
        {"routes": {"a.test": {"target": "deny", "substitutions": [rule]}}},
    )
    assert check_credential_overrides(lock, ["ids"]) == {"ids"}
    # A substitution key may be absent: planning refuses only a live route that
    # derives placeholders from it (`substitution_key_missing`, S9 9.8).
    assert credential_values(lock, {}) == {}
    with pytest.raises(Refused) as collided:
        credential_values(lock, {"ids": "id"})
    assert collided.value.refusals[0].code == "substitution_key_short"


def test_a_route_credential_may_be_absent_only_when_the_route_cannot_go_live() -> None:
    # Under S9 9.8, a live route needs its credential value. A route that cannot
    # go live (passed in `absent`) runs without it, like a substitution key.
    lock = _lock_with(
        {"key": CredentialIdentity("mediated", "a.test/", placeholder="sk-1")},
        {},
        {"routes": {"a.test": {"target": "real", "credentials": ["key"]}}},
    )
    with pytest.raises(Refused) as refused:
        credential_values(lock, {})
    assert refused.value.refusals[0].code == "credential_unavailable"
    assert credential_values(lock, {}, absent={"key"}) == {}
    assert credential_values(lock, {"key": "tok"}) == {"key": "tok"}


@pytest.mark.parametrize("shared_with_live", [False, True])
def test_a_deny_identity_is_required_if_a_live_route_also_names_it(
    shared_with_live: bool,
) -> None:
    routes: dict[str, JsonValue] = {
        "deny.test": {"target": "deny", "credentials": ["key"]}
    }
    if shared_with_live:
        routes["live.test"] = {"target": "real", "credentials": ["key"]}
    lock = _lock_with(
        {"key": CredentialIdentity("mediated", "deny.test/", placeholder="sk-1")},
        {},
        {"routes": routes},
    )
    absent = absent_identities(lock, {})
    if shared_with_live:
        with pytest.raises(Refused) as refused:
            credential_values(lock, {}, absent=absent)
        assert refused.value.refusals[0].code == "credential_unavailable"
    else:
        assert credential_values(lock, {}, absent=absent) == {}


def test_the_launcher_delivers_the_granted_placeholder_and_never_the_value() -> None:
    need_file = {
        "name": "files",
        "position": {"query": "key"},
        "placeholder": {"file": "keys/api"},
    }
    declared = Manifest.from_document(
        component(
            {"name": "a.test", "credentials": [KEY_NEED]},
            {"name": "b.test", "optional": True, "credentials": [need_file]},
            credentials=[{"name": "plain", "use": "insecure_plaintext", "scope": "s"}],
        )
    )
    identities = {
        "key": CredentialIdentity("mediated", "a.test/", placeholder="sk-1"),
        "other": CredentialIdentity("mediated", "b.test/", placeholder="sk-2"),
        "plain": CredentialIdentity("insecure_plaintext", "s"),
    }
    granted = {"api": "key", "files": "other", "plain": "plain"}
    assert plaintext_grants(declared, granted) == {"plain": "plain"}
    assert placeholders(declared, granted, identities) == (
        {"API_KEY": "sk-1"},
        (("keys/api", "sk-2"),),
    )
    assert placeholders(declared, {"plain": "plain"}, identities) == ({}, ())


def test_a_placeholder_file_is_written_after_the_directories_through_no_link(
    tmp_path: Path,
) -> None:
    root = tmp_path / "scratch"
    root.mkdir()
    write_placeholder(root, "keys/api", "sk-1")
    assert (root / "keys" / "api").read_text() == "sk-1"
    write_placeholder(root, "keys/api", "sk-2")  # a restored file is replaced
    assert (root / "keys" / "api").read_text() == "sk-2"
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    (root / "file").symlink_to(outside / "file")
    with pytest.raises(OSError):
        write_placeholder(root, "link/api", "sk-1")
    write_placeholder(root, "file", "sk-1")  # the link is replaced, never followed
    assert not (root / "file").is_symlink() and (root / "file").read_text() == "sk-1"
    assert list(outside.iterdir()) == []


def test_the_local_launcher_writes_placeholder_files_before_the_host_starts(
    tmp_path: Path,
) -> None:
    package = make_package(tmp_path / "p")
    out = tmp_path / "seen.json"
    command = host_script(
        tmp_path,
        f"""
        seen = {{"file": open("keys/api").read(), "env": os.environ.get("API_KEY")}}
        open({str(out)!r}, "w").write(json.dumps(seen))
        """,
    )
    launcher = LocalProcessLauncher(tmp_path / "attempts", command=command)
    spec: LaunchSpec = spec_for(
        package,
        environment={"API_KEY": "sk-1"},
        placeholder_files=(("keys/api", "sk-2"),),
    )

    async def scenario() -> None:
        handle = await launcher.start(spec, bootstrap("pilot"))
        assert await handle.wait_exit() == 0
        await handle.collect()

    asyncio.run(asyncio.wait_for(scenario(), 60))
    assert json.loads(out.read_text()) == {"file": "sk-2", "env": "sk-1"}


@pytest.mark.parametrize("abi", [0, 3, 4])
@pytest.mark.parametrize("level", ["debug", "L2"])
def test_mediator_confinement_is_checked_during_planning(abi: int, level: str) -> None:
    document = run_spec(
        {"x": instance("a", network=["a.test"])},
        options={"isolation": level},
        network={"routes": {"a.test": real(scheme="http")}},
    )
    result = plan(
        RunSpec.from_document(document),
        stub_resolver(a=component({"name": "a.test"})),
        support=dataclasses.replace(SPEC_SUPPORT, mediator_confined=abi >= 4),
        seed_source=lambda: 7,
    )
    refused = found(result, "mediator_unconfined")
    notices = [n for n in result.notices if n.code == "mediator_unconfined"]
    assert bool(refused) == (level == "L2" and abi < 4)
    assert bool(notices) == (level == "debug")
    if refused:
        assert refused[0].refusal_class is ENGINEERING
        assert refused[0].stopped and refused[0].why and refused[0].fix


def test_a_body_limit_above_the_transport_maximum_is_a_named_refusal() -> None:
    _read({"a.test": real(max_body=MAX_BODY)})
    with pytest.raises(Refused) as raised:
        _read({"a.test": real(max_body=MAX_BODY + 1)})
    refusal = raised.value.refusals[0]
    assert refusal.code == "route_max_body_invalid"
    assert refusal.pointer == "/network/routes/a.test/max_body"
    assert refusal.refusal_class is VALIDITY


@pytest.mark.parametrize("member", ["miss", "side_effects", "timeout", "limits"])
def test_a_recording_refuses_live_route_members(member: str) -> None:
    route = {
        "target": {"recording": {"run": SOURCE_ID}},
        "duration_source": {"kind": "measured"},
    }
    route[member] = real().get(member, "live")
    with pytest.raises(DeclarationError) as raised:
        _read({"r.test": route})
    assert raised.value.pointer == f"/network/routes/r.test/{member}"


@pytest.mark.parametrize("value", ["", "x" * 31, "é" * 15, "é" * 16, "x" * 32])
def test_a_supplied_substitution_key_has_at_least_32_utf8_bytes(value: str) -> None:
    lock = _lock_with(
        {"ids": CredentialIdentity("substitution_key")},
        {},
        {
            "routes": {
                "a.test": {
                    "target": "deny",
                    "substitutions": [
                        {"field": "/id", "derived": {"key": "ids", "prefix": "id-"}}
                    ],
                }
            }
        },
    )
    if len(value.encode()) >= 32:
        assert credential_values(lock, {"ids": value}) == {"ids": value}
    else:
        with pytest.raises(Refused) as raised:
            credential_values(lock, {"ids": value})
        refusal = raised.value.refusals[0]
        assert refusal.code == "substitution_key_short"
        assert refusal.refusal_class is ENGINEERING
        assert refusal.stopped and refusal.why and refusal.fix
        if value:
            assert value not in str(refusal)


def test_every_granted_placeholder_on_one_route_selects_its_credential() -> None:
    """S9 9.8: several placeholders select credentials at the same position.

    Two positions are refused by test_the_grants_of_one_instance_on_a_route_share_one_position.
    """
    from awere.localrun.network import route_table
    from awere.network.policy import Placed, place

    second = {**KEY_NEED, "name": "other", "placeholder": {"environment": "OTHER_KEY"}}
    result = keyed(
        KEY_NEED,
        second,
        route=real(credentials=["key", "spare"], **POLICY),
        identities={"key": mediated(), "spare": mediated(placeholder="sk-2")},
        grants={"api": "key", "other": "spare"},
    )
    assert result.ok, result.refusals
    assert result.lock is not None
    declared = Manifest.from_document(
        component({"name": "api.example.org", "credentials": [KEY_NEED, second]})
    )
    table = route_table(
        result.lock, {result.lock.instances["x"].component.manifest: declared}
    )
    assert table is not None
    for placeholder, identity in [("sk-1", "key"), ("sk-2", "spare")]:
        placed = place(
            table,
            table.routes[0],
            "x",
            "POST",
            "/v1/chat",
            (("authorization", f"Bearer {placeholder}"),),
            b"",
            {"key": "real-first", "spare": "real-second"},
        )
        assert isinstance(placed, Placed), placed
        assert placed.identity == identity
        assert (
            "authorization",
            "Bearer real-" + ("first" if identity == "key" else "second"),
        ) in placed.headers


def test_a_current_lock_replans_with_the_query_allow_list() -> None:
    from awere.localrun.network import route_table
    from awere.lock.planning import lock_spec
    from awere.network.http import Request
    from awere.network.policy import Denied, admit
    from awere.network.table import PROXY_PORT

    vector = Path(__file__).parents[2] / "spec/vectors/network-query-lock-1.json"
    document = json.loads(vector.read_bytes())
    old = Lock.from_document(document)
    declaration = component({"name": "api.example.org", "credentials": [KEY_NEED]})
    resolver = stub_resolver(a=declaration)
    result = plan(lock_spec(old), resolver, support=SPEC_SUPPORT, seed_source=lambda: 7)
    assert result.lock is not None, result.refusals
    assert result.lock.digest == old.digest
    declared = Manifest.from_document(declaration)
    table = route_table(
        result.lock, {result.lock.instances["x"].component.manifest: declared}
    )
    assert table is not None
    request = Request(
        "POST",
        "https://api.example.org/v1/chat?beta=true",
        (("host", "api.example.org"), ("authorization", "Bearer sk-1")),
        b"",
    )
    assert admit(table, "x", PROXY_PORT, request) == Denied(
        "query_not_allowed", detail="beta"
    )


@pytest.mark.parametrize(
    "key",
    [
        "worker.42",
        "api_v2.test",
        "a..test",
        "-worker.test",
        "api-.test",
        "x" * 64 + ".test",
        ".".join(["x" * 63] * 4),
    ],
)
def test_invalid_route_name_is_refused_before_dispatch(key: str) -> None:
    from awere.base.launch.containment import PROXY_PORT
    from awere.network.http import Request
    from awere.network.policy import Denied, admit
    from awere.network.table import from_lock

    route = real(scheme="http", port=8080, base={"port": 18100})
    network = {"routes": {key: route}}
    result = planned(
        {"x": instance("a", network=[key])},
        stub_resolver(a=component({"name": key})),
        network=network,
    )
    assert result.lock is None
    (refusal,) = found(result, "route_address_refused")
    assert "nonnumeric last part" in refusal.fix
    table = from_lock(network, {"x": [key]})
    for port, target in [(18100, "/"), (PROXY_PORT, f"http://{key}:8080/")]:
        request = Request("GET", target, (("host", f"{key}:8080"),), b"")
        assert admit(table, "x", port, request) == Denied("authority_invalid")
