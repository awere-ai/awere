"""Vectors for the authored formats and name resolution before recording."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from awere import runs
from awere.base.canonical import canonical_bytes
from awere.base.lock.reading import DeclarationError
from awere.base.refusal import Refused
from awere.base.schema import read_schema, validate
from awere.experiment.index import ComponentRow, DataRow, Index, parse_index
from awere.lock.lock import Lock
from awere.lock.planning import plan
from awere.lock.runspec import RunSpec
from awere.runs.changes import Settings
from tests.support.lock_fixtures import instance, manifest, run_spec, stub_resolver

SPEC = Path(__file__).parents[2] / "spec"
DATA = "sha256:" + "b" * 64


def cases(name: str) -> list[dict[str, Any]]:
    return json.loads((SPEC / f"vectors/{name}.json").read_bytes())["cases"]


@pytest.mark.parametrize("case", cases("experiment-index-1"), ids=lambda x: x["name"])
def test_index_vectors(tmp_path: Path, case: dict[str, Any]) -> None:
    document = case["document"]
    raw = canonical_bytes(document)
    if case["expected"] == "valid":
        index = parse_index(tmp_path, raw)
        schema = read_schema(SPEC / "schema/awere/schemas/experiment-index-1.0.json")
        assert validate(schema, document) == document
        assert (
            index.to_bytes()
            == (json.dumps(document, sort_keys=True, indent=2) + "\n").encode()
        )
        assert parse_index(tmp_path, index.to_bytes()) == index
    else:
        with pytest.raises(Refused) as error:
            parse_index(tmp_path, raw)
        assert error.value.refusal.code == case["expected"]
        if case["name"] == "unsorted-components":
            assert (
                "Unicode code-point string order by (name, version)"
                in error.value.refusal.why
            )
            assert (
                "sort index.json component rows by name, then by version"
                in error.value.refusal.fix
            )


@pytest.mark.parametrize("case", cases("run-spec-1"), ids=lambda x: x["name"])
def test_run_spec_vectors(case: dict[str, Any]) -> None:
    document = case["document"]
    if case["expected"] == "valid":
        runs.read_spec(document)
    else:
        with pytest.raises(Refused) as error:
            runs.read_spec(document)
        assert error.value.refusal.code == case["expected"]
        if "pointer" in case:
            assert error.value.refusal.pointer == case["pointer"]


@pytest.mark.parametrize("case", cases("change-set-1"), ids=lambda x: x["name"])
def test_change_vectors(tmp_path: Path, case: dict[str, Any]) -> None:
    document = case["document"]
    path = tmp_path / "changes.json"
    path.write_bytes(canonical_bytes(document))
    if case["expected"] == "valid":
        changes = runs.read_changes(path)
        expected = {
            "set": (runs.MergeConfig,),
            "authored-example": (
                runs.Rebind,
                runs.MergeConfig,
                runs.Inject,
                runs.ReplacePending,
                Settings,
            ),
            "recorded-example": (runs.Rebind, runs.Inject, runs.ReplacePending),
        }
        assert tuple(type(change) for change in changes) == expected.get(
            case["name"], (runs.Rebind,)
        )
        if case["name"] == "path":
            (change,) = changes
            assert isinstance(change, runs.Rebind)
            assert change.component == tmp_path / "worker"
    else:
        with pytest.raises(Refused) as error:
            runs.read_changes(path)
        assert error.value.refusal.code == case["expected"]


def test_component_and_group_data_use_one_snapshot() -> None:
    base: Any = run_spec(
        {"x": instance(data_bindings={"corpus": {"name": "sample"}})},
        version=1,
        dynamic_instances=[
            {
                "id": "workers",
                "component": "c",
                "connections": [],
                "max_instances": 2,
                "managers": ["x"],
                "data_bindings": {"corpus": {"name": "sample"}},
            }
        ],
    )
    base["components"] = {"c": {"component": "alice.echo.worker"}}
    resolver = stub_resolver(
        c=manifest(
            version=1,
            data={"corpus": {"bound": True, "mount": "/data/corpus", "mode": "ro"}},
        )
    )
    package = resolver.component(
        RunSpec.from_document(run_spec({"x": instance()})).components["c"]
    ).package_digest
    index = Index(
        components={
            ("alice.echo.worker", "1.0.0"): ComponentRow(
                "alice.echo.worker", "1.0.0", package
            )
        },
        data={DATA: DataRow(DATA, ("sample",))},
    )
    count = 0

    def read_index() -> Index:
        nonlocal count
        count += 1
        return index

    # The stub resolver accepts the explicit package digest as well as fixture paths.
    named = plan(
        RunSpec.from_document(base),
        resolver,
        read_index=read_index,
        seed_source=lambda: 19,
    )
    assert named.lock is not None, named.refusals
    assert count == 1
    assert [item.pointer for item in named.references] == [
        "/components/c",
        "/instances/x/data_bindings/corpus",
        "/dynamic_instances/0/data_bindings/corpus",
    ]
    assert named.references[0].resolved == "alice.echo.worker@1.0.0"
    assert any(n.code == "component_version_implied" for n in named.notices)
    by_digest = copy.deepcopy(base)
    by_digest["components"]["c"] = {"digest": package}
    by_digest["instances"]["x"]["data_bindings"]["corpus"] = {"digest": DATA}
    by_digest["dynamic_instances"][0]["data_bindings"]["corpus"] = {"digest": DATA}
    existing = plan(RunSpec.from_document(by_digest), resolver, seed_source=lambda: 19)
    assert existing.lock is not None, existing.refusals
    assert named.lock.canonical_bytes() == existing.lock.canonical_bytes()
    locked: Any = named.lock.to_document()
    assert locked["version"] == 1
    locked["instances"]["x"]["data_bindings"]["corpus"] = {"name": "sample"}
    with pytest.raises(DeclarationError, match="name"):
        Lock.from_document(locked)


def test_two_versions_of_an_installed_component_can_run_together() -> None:
    resolver = stub_resolver(a=manifest(), b=manifest())
    first = resolver.components["pkg/a"].package_digest
    second = resolver.components["pkg/b"].package_digest
    name = "alice.echo.worker"
    index = Index(
        components={
            (name, "1.0.0"): ComponentRow(name, "1.0.0", first),
            (name, "2.0.0"): ComponentRow(name, "2.0.0", second),
        }
    )
    document = run_spec(
        {"x": instance(name), "y": instance("other")}, options={"seed": 0}
    )
    document["components"] = {
        name: "1.0.0",
        "other": {"component": name, "version": "2.0.0"},
    }
    result = plan(RunSpec.from_document(document), resolver, read_index=lambda: index)
    assert result.lock is not None, result.refusals
    assert result.lock.same_instant_order.seed == 0
    assert result.lock.instances["x"].component.package_digest == first
    assert result.lock.instances["y"].component.package_digest == second
    assert [ref.document() for ref in result.references] == [
        {
            "pointer": f"/components/{name}",
            "reference": "1.0.0",
            "resolved": f"{name}@1.0.0",
            "digest": first,
        },
        {
            "pointer": "/components/other",
            "reference": {"component": name, "version": "2.0.0"},
            "resolved": f"{name}@2.0.0",
            "digest": second,
        },
    ]


_LOOKUPS = json.loads((SPEC / "vectors/experiment-index-1.json").read_bytes())


@pytest.mark.parametrize("case", _LOOKUPS["lookups"], ids=lambda x: x["name"])
def test_name_lookup_vectors(tmp_path: Path, case: dict[str, Any]) -> None:
    from awere.base.lock.selectors import ComponentName

    document = copy.deepcopy(_LOOKUPS["lookup_index"])
    if "also_tracks" in case:
        document["components"].append(case["also_tracks"])
        document["components"].sort(key=lambda row: (row["name"], row["version"]))
    index = parse_index(tmp_path, canonical_bytes(document))
    reference = case["reference"]

    def resolve() -> dict[str, str]:
        if "component" not in reference:
            return {"digest": index.resolve_data(reference["name"], "planning data")}
        version, digest = index.resolve_component(
            ComponentName.read(reference, ""), "planning a component"
        )
        return {"version": version, "digest": digest}

    if isinstance(case["expected"], dict):
        assert resolve() == case["expected"]
    else:
        with pytest.raises(Refused) as error:
            resolve()
        assert error.value.refusal.code == case["expected"]
