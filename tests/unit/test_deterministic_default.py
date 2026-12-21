"""A component that does not declare `deterministic` is not deterministic (S2 2.3).

the manifest member, the `hello` restatement, the lock's retry and
run control all read an absent `deterministic` as false.
"""

from __future__ import annotations

from dataclasses import replace

from awere.attempt.policy import InstancePolicy, policy_from_lock
from awere.base.canonical import JsonValue
from awere.base.generated import host_protocol_1 as wire
from awere.base.launch.declarations import declarations_from_manifest
from awere.base.lock.manifest import Manifest
from awere.localrun.hosts import _difference
from awere.lock.planning import plan
from awere.lock.runspec import RunSpec
from tests.support.lock_fixtures import (
    SPEC_SUPPORT,
    instance,
    manifest,
    run_spec,
    stub_resolver,
)

TIMEBASE = 10


def _undeclared() -> dict[str, JsonValue]:
    """A manifest document without `deterministic`."""
    document = manifest()
    del document["deterministic"]
    return document


def test_a_manifest_that_omits_deterministic_is_not_deterministic() -> None:
    read = Manifest.from_document(_undeclared())
    assert read.deterministic is False
    assert read.to_document()["deterministic"] is False
    assert Manifest.from_document(manifest()).deterministic is True


def test_a_hello_that_omits_deterministic_agrees_with_that_manifest() -> None:
    expected = declarations_from_manifest(
        Manifest.from_document(_undeclared()), TIMEBASE
    )
    assert expected.deterministic is False and expected.retry == "none"
    # The SDK host's hello omits a member equal to its default.
    sent = wire.BINDING.to_value(expected)
    assert "deterministic" not in sent
    claimed = wire.BINDING.from_value("Declarations", sent)
    assert isinstance(claimed, wire.Declarations)
    assert claimed.deterministic is False
    assert _difference(expected, claimed) is None
    # A host that claims determinism for that manifest differs from it.
    lying = replace(claimed, deterministic=True)
    assert _difference(expected, lying) == "differs in deterministic"
    # And a host that omits it differs from a manifest that declares it.
    declared = declarations_from_manifest(Manifest.from_document(manifest()), TIMEBASE)
    assert _difference(declared, claimed) is not None


def test_the_retry_default_follows() -> None:
    resolver = stub_resolver(plain=_undeclared(), claimed=manifest())
    spec = RunSpec.from_document(
        run_spec(
            {"p": instance("plain"), "c": instance("claimed")},
            options={"end": {"logical_end": "10"}},
        )
    )
    result = plan(spec, resolver, seed_source=lambda: 1, support=SPEC_SUPPORT)
    assert not result.refusals, result.refusals
    lock = result.lock
    assert lock is not None
    assert lock.instances["p"].retry == "none"
    assert lock.instances["c"].retry == "single_step"
    manifests = {
        component.manifest: Manifest.from_document(document)
        for component, document in (
            (lock.instances["p"].component, _undeclared()),
            (lock.instances["c"].component, manifest()),
        )
    }
    policy = policy_from_lock(lock, manifests)
    assert policy.of("p").deterministic is False and policy.of("p").retry == "none"
    assert policy.of("c").deterministic is True
    assert policy.of("c").retry == "single_step"
    # Asking for a retry that the undeclared manifest does not allow is refused.
    asked = RunSpec.from_document(
        run_spec(
            {"p": instance("plain", retry="single_step")},
            options={"end": {"logical_end": "10"}},
        )
    )
    refused = plan(asked, resolver, seed_source=lambda: 1, support=SPEC_SUPPORT)
    assert [r.code for r in refused.refusals] == ["retry_above_manifest"]
    # Run control's own defaults are those of an undeclared manifest.
    assert InstancePolicy().deterministic is False
    assert InstancePolicy().retry == "none"
