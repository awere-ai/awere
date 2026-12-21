"""Bound data entries: formats, planning, package parts and legacy continuation (S2, S6)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from awere.base.lock.manifest import Manifest
from awere.base.lock.reading import DeclarationError
from awere.base.tar import BundleError
from awere.lock.lock import Lock
from awere.lock.planning import lock_spec
from awere.lock.runspec import RunSpec
from awere.package.layout import check_data, declared_data
from tests.support.lock_fixtures import (
    instance,
    lock_as_version,
    manifest,
    run_spec,
    stub_resolver,
)
from tests.unit.test_lock_planning import codes, planned

DIGEST = "sha256:" + "a" * 64
ENTRY = {"mount": "/data/corpus", "mode": "ro", "bound": True}


def test_manifest_round_trip_and_false_flags_are_omitted() -> None:
    parsed = Manifest.from_document(manifest(version=1, data={"corpus": ENTRY}))
    assert parsed.data[0].bound and not parsed.data[0].optional
    assert Manifest.from_document(parsed.to_document()) == parsed
    parsed = Manifest.from_document(
        manifest(
            version=1,
            data={"plain": {"mount": "plain", "bound": False, "optional": False}},
        )
    )
    assert parsed.to_document()["data"] == {"plain": {"mount": "plain"}}


def test_manifest_with_a_bound_network_name_uses_version_1() -> None:
    network = [{"name": "api", "bound": True}]
    parsed = Manifest.from_document(
        manifest(version=1, data={"corpus": ENTRY}, network=network)
    )
    document = parsed.to_document()
    assert document["version"] == 1
    assert Manifest.from_document(document) == parsed
    alone = Manifest.from_document(manifest(version=1, network=network))
    assert alone.to_document()["version"] == 1


@pytest.mark.parametrize(
    "entry,version,pointer",
    [
        ({**ENTRY, "mode": "rw"}, 1, "/data/corpus/mode"),
        ({"mount": "data", "optional": True}, 1, "/data/corpus/optional"),
        ({**ENTRY, "optional": "yes"}, 1, "/data/corpus/optional"),
    ],
)
def test_invalid_data_declarations(entry: Any, version: int, pointer: str) -> None:
    with pytest.raises(DeclarationError) as error:
        Manifest.from_document(manifest(version=version, data={"corpus": entry}))
    assert error.value.pointer == pointer


def test_bound_mounts_cannot_overlap_other_entries() -> None:
    with pytest.raises(DeclarationError, match="overlaps"):
        Manifest.from_document(
            manifest(
                version=1,
                data={"corpus": ENTRY, "nested": {"mount": "/data/corpus/nested"}},
            )
        )


@pytest.mark.parametrize(
    "optional,present,code",
    [(False, ["corpus"], "data_part_undeclared"), (True, [], "data_part_missing")],
)
def test_package_parts_follow_required_and_optional_entries(
    optional: bool, present: list[str], code: str
) -> None:
    document = manifest(version=1, data={"corpus": {**ENTRY, "optional": optional}})
    names = declared_data(json.dumps(document).encode())
    assert names is not None
    with pytest.raises(BundleError) as error:
        check_data("package", present, names)
    assert error.value.code == code
    check_data("package", ["corpus"] if optional else [], names)


def test_current_run_spec_refuses_launch_mounts() -> None:
    document = run_spec(
        {
            "x": instance(
                launch={
                    "launcher": "local",
                    "mounts": [{"mount": "/data/corpus", "source": {"digest": DIGEST}}],
                }
            )
        },
    )
    with pytest.raises(DeclarationError) as error:
        RunSpec.from_document(document)
    assert error.value.pointer == "/instances/x/launch/mounts"


@pytest.mark.parametrize(
    "source",
    [
        {},
        {"mount": "/data"},
        {"digest": "bad"},
        {"path": 1},
        {"path": "/data", "extra": True},
    ],
)
def test_data_source_shape_is_strict(source: Any) -> None:
    with pytest.raises(DeclarationError):
        RunSpec.from_document(
            run_spec({"x": instance(data_bindings={"corpus": source})}, version=1)
        )


@pytest.mark.parametrize(
    "data,bindings,expected",
    [
        ({}, {"corpus": {"digest": DIGEST}}, ["data_binding_undeclared"]),
        (
            {"corpus": {"mount": "corpus"}},
            {"corpus": {"digest": DIGEST}},
            ["data_binding_undeclared"],
        ),
        ({"corpus": ENTRY}, {}, ["data_binding_missing"]),
        ({"corpus": {**ENTRY, "optional": True}}, {}, []),
        ({"corpus": ENTRY}, {"corpus": {"digest": DIGEST}}, []),
    ],
)
def test_planning_checks_declared_and_required_entries(
    data: Any, bindings: Any, expected: list[str]
) -> None:
    result = planned(
        {"x": instance(data_bindings=bindings)},
        version=1,
        resolver=stub_resolver(c=manifest(version=1, data=data)),
    )
    assert codes(result) == expected


def test_current_lock_and_replan_keep_bindings_for_instances_and_groups() -> None:
    bindings = {"corpus": {"digest": DIGEST, "path": "/srv/corpus"}}
    group = {
        "id": "workers",
        "component": "c",
        "connections": [],
        "max_instances": 2,
        "managers": ["x"],
        "data_bindings": bindings,
    }
    result = planned(
        {"x": instance(data_bindings=bindings)},
        version=1,
        dynamic_instances=[group],
        resolver=stub_resolver(c=manifest(version=1, data={"corpus": ENTRY})),
    )
    assert result.lock is not None, result.refusals
    lock = result.lock
    document: Any = lock.to_document()
    assert document["version"] == 1
    assert "mounts" not in document["instances"]["x"]["launch"]
    assert document["instances"]["x"]["data_bindings"] == bindings
    assert document["dynamic_instances"][0]["data_bindings"] == bindings
    assert Lock.from_document(document) == lock
    spec = lock_spec(lock)
    assert spec.instances["x"].data_bindings == bindings
    assert spec.dynamic_instances[0].data_bindings == bindings
    document["instances"]["x"]["data_bindings"] = {"Bad_Name": {"digest": DIGEST}}
    with pytest.raises(DeclarationError, match="data entry name"):
        Lock.from_document(document)


@pytest.mark.parametrize("version", [2, 3])
def test_legacy_mounts_lock_is_refused(version: int) -> None:
    result = planned({"x": instance()})
    assert result.lock is not None
    document: Any = lock_as_version(result.lock.to_document(), version)
    if version == 3:
        document["instances"]["x"]["network_bindings"] = {"api": "example.test"}
        document["instances"]["x"]["network"] = ["example.test"]
    document["instances"]["x"]["launch"]["mounts"] = [
        {"mount": "/data/corpus", "source": {"digest": DIGEST}}
    ]
    with pytest.raises(DeclarationError, match="reads version 1"):
        Lock.from_document(document)


def test_package_scenario_with_required_bound_data_names_run_spec_scenario() -> None:
    from pathlib import Path

    from awere.component_conformance.scenario import _spec
    from awere.package.scenario import ScenarioFault

    with pytest.raises(ScenarioFault) as error:
        _spec(
            Path("package"),
            {},
            manifest(version=1, data={"corpus": ENTRY}),
            [],
            [],
            None,
        )
    assert "run-spec scenario with data_bindings" in error.value.fix


def test_an_overridden_optional_part_is_not_in_the_sandbox_profile() -> None:
    from awere.sandbox.planning import package_data

    parsed = Manifest.from_document(
        manifest(version=1, data={"corpus": {**ENTRY, "optional": True}})
    )
    assert len(package_data(parsed)[0]) == 1
    assert package_data(parsed, {"corpus": "/host/corpus"}) == ((), ())


def test_group_binding_checks_are_the_same_as_instance_checks() -> None:
    group = {
        "id": "workers",
        "component": "c",
        "connections": [],
        "max_instances": 2,
        "managers": ["x"],
    }
    resolver = stub_resolver(c=manifest(version=1, data={"corpus": ENTRY}))
    result = planned(
        {"x": instance(data_bindings={"corpus": {"digest": DIGEST}})},
        version=1,
        dynamic_instances=[group],
        resolver=resolver,
    )
    assert codes(result) == ["data_binding_missing"]
    group["data_bindings"] = {"wrong": {"path": "/host"}}
    result = planned(
        {"x": instance(data_bindings={"corpus": {"digest": DIGEST}})},
        version=1,
        dynamic_instances=[group],
        resolver=resolver,
    )
    assert codes(result) == ["data_binding_undeclared", "data_binding_missing"]


@pytest.mark.parametrize(
    "mounts", [[], [{"source": {"digest": DIGEST}, "mount": "/data/corpus"}]]
)
def test_current_spec_refuses_group_launch_mounts_even_when_empty(mounts: Any) -> None:
    group = {
        "id": "workers",
        "component": "c",
        "connections": [],
        "max_instances": 2,
        "managers": ["x"],
        "launch": {"launcher": "local", "mounts": mounts},
    }
    with pytest.raises(DeclarationError) as error:
        RunSpec.from_document(
            run_spec({"x": instance()}, version=1, dynamic_instances=[group])
        )
    assert error.value.pointer == "/dynamic_instances/0/launch/mounts"
