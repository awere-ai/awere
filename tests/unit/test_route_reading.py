"""Route declarations fail at the reader, before planning or table construction."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, cast

import pytest

from awere.base.lock.manifest import Manifest
from awere.base.lock.reading import DeclarationError
from awere.base.schema import validate
from awere.cli.entry import main
from awere.experiment.directory import Experiment
from awere.localrun.network import route_table
from awere.lock.lock import Lock
from awere.lock.planning import plan
from awere.lock.runspec import ROUTE_MEMBERS, RunSpec
from tests.support.format_schemas import SCHEMAS, schema_of
from tests.support.lock_fixtures import (
    SPEC_SUPPORT,
    instance,
    manifest,
    run_spec,
    stub_resolver,
)
from tests.unit.test_planning_network import real

PIN = {"address": "127.0.0.1", "port": 8000}
# Every top-level Route member gets a wrong-type case; nested cases exercise the
# schema's structs, lists, unions, scalar bounds and closed values as well.
BAD_ROUTES: list[dict[str, Any]] = [
    {member: None} for member in ("target", *ROUTE_MEMBERS, "pin")
] + [
    {"cache": {}},
    {"cache": {"run": 1}},
    {"cache": {"run": "baseline", "route": "b.test"}},
    {"target": "deny", "cache": {"run": "baseline"}},
    {"scheme": "HTTP"},
    {"port": True},
    {"port": 0},
    {"port": 65536},
    {"base": {}},
    {"base": {"port": "8000"}},
    {"base": {"port": True}},
    {"base": {"port": 1023}},
    {"base": {"port": 65536}},
    {"base": {"port": 8000, "extra": 1}},
    {"timeout": "abc"},
    {"timeout": "1/0"},
    {"limits": []},
    {"limits": {}},
    {"limits": {"requests": True, "bytes": "none"}},
    {"limits": {"requests": -1, "bytes": "none"}},
    {"limits": {"requests": "none", "bytes": "unlimited"}},
    {"limits": {"requests": "none", "bytes": False}},
    {"limits": {"requests": 0, "bytes": 0, "extra": 1}},
    {"methods": "GET"},
    {"methods": [1]},
    {"paths": [""]},
    {"query": [False]},
    {"request_headers": [{}]},
    {"response_headers": [0]},
    {"credentials": [1]},
    {"credentials": ["Bad_id"]},
    {"data_policy": ""},
    {"private": "true"},
    {"side_effects": "true"},
    {"duration_source": {}},
    {"duration_source": {"kind": True}},
    {"duration_source": {"kind": "declard"}},
    {"duration_source": {"kind": "measured", "duration": "1"}},
    {"duration_source": {"kind": "declared", "duration": 1}},
    {"duration_source": {"kind": "declared", "duration": "abc"}},
    {"duration_source": {"kind": "declared", "from": True}},
    {"duration_source": {"kind": "declared", "model": []}},
    {"duration_source": {"kind": "declared", "model": {}}},
    {"duration_source": {"kind": "declared", "model": {"package": 1}}},
    {
        "duration_source": {
            "kind": "declared",
            "model": {"package": "p", "parameters": []},
        }
    },
    {"target": {}},
    {"target": {"package": 1}},
    {"target": {"recording": "bad"}},
    {"target": {"recording": "sha256:" + "a" * 64}},
    {"target": {"recording": {"name": "sample"}}},
    {"target": {"package": "p", "recording": "sha256:" + "a" * 64}},
    {"target": "other"},
    {"max_body": True},
    {"max_body": 0},
    {"match_ignore": {"headers": "x"}},
    {"match_ignore": {"headers": [1]}},
    {"match_ignore": {"fields": "x"}},
    {"match_ignore": {"fields": [""]}},
    {"match_ignore": {"fields": ["id"]}},  # RFC 6901: a pointer begins with /
    {"match_ignore": {"fields": ["/a~2"]}},
    {"match_ignore": {"fields": ["/a~~01"]}},  # read left to right
    {"match_ignore": {"extra": []}},
    {"substitutions": [1]},
    {"substitutions": [{"value": 1, "placeholder": "p"}]},
    {"substitutions": [{"value": "Bad_id", "placeholder": "p"}]},
    {"substitutions": [{"value": "id", "placeholder": False}]},
    {"substitutions": [{"value": "id", "placeholder": ""}]},
    {"substitutions": [{"value": "id", "placeholder": "p", "request": {}}]},
    {"substitutions": [{"field": 1, "derived": {"key": "id", "prefix": ""}}]},
    {"substitutions": [{"field": "header:x", "derived": []}]},
    {"substitutions": [{"field": "header:x", "derived": {}}]},
    {"substitutions": [{"field": "header:x", "derived": {"key": 1, "prefix": ""}}]},
    {"substitutions": [{"field": "header:x", "derived": {"key": "id", "prefix": 1}}]},
    {"pin": {}},
    {"pin": {"address": 1, "port": 8000}},
    {"pin": {"address": "", "port": 8000}},
    {"pin": {**PIN, "port": True}},
    {"pin": {**PIN, "port": 0}},
    {"pin": {**PIN, "port": 65536}},
]


def document(version: int = 1, **route: Any) -> Any:
    return run_spec(
        {"x": instance("a", network=["a.test"])},
        version=version,
        network={"routes": {"a.test": real(**({"pin": PIN} | route))}},
    )


def test_wrong_type_cases_cover_the_published_route_members() -> None:
    schema = json.loads((SCHEMAS / "run-spec-1.0.json").read_text())
    assert set(schema["types"]["Route"]["fields"]) == {
        key for case in BAD_ROUTES for key in case
    }


@pytest.mark.parametrize("version", [1])
@pytest.mark.parametrize("bad", [*BAD_ROUTES, {"inference": True}])
def test_route_members_are_refused_by_both_readers(version: int, bad: Any) -> None:
    spec = document(version)
    result = plan(
        RunSpec.from_document(spec),
        stub_resolver(a=manifest(version=1, network=[{"name": "a.test"}])),
        support=SPEC_SUPPORT,
        seed_source=lambda: 7,
    )
    assert result.lock is not None, result.refusals
    lock: Any = result.lock.to_document()
    for reader, doc in ((RunSpec.from_document, spec), (Lock.from_document, lock)):
        doc["network"]["routes"]["a.test"].update(copy.deepcopy(bad))
        with pytest.raises(DeclarationError) as caught:
            reader(doc)
        assert caught.value.pointer.startswith("/network/routes/a.test/")


@pytest.mark.parametrize("version", [1])
@pytest.mark.parametrize(
    "route",
    [
        {},
        {
            "scheme": "http",
            "port": 8080,
            "base": {"port": 18100},
            "private": False,
            "methods": ["GET"],
            "paths": ["/"],
            "query": [],
            "request_headers": [],
            "response_headers": [],
            "credentials": [],
            "substitutions": [],
            "match_ignore": {"headers": ["date"], "fields": ["/id"]},
            "data_policy": "public",
            "max_body": 1,
            "limits": {"requests": 0, "bytes": 0},
        },
        {"duration_source": {"kind": "declared", "duration": "1/2"}},
    ],
)
def test_accepted_route_plans_a_schema_valid_lock_and_builds_a_table(
    version: int, route: Any
) -> None:
    spec = document(version, **route)
    declared = manifest(version=1, network=[{"name": "a.test"}])
    result = plan(
        RunSpec.from_document(spec),
        stub_resolver(a=declared),
        support=SPEC_SUPPORT,
        seed_source=lambda: 7,
    )
    assert result.ok, result.refusals
    assert result.lock is not None
    written = result.lock.to_document()
    validate(schema_of("run-spec", version), spec)
    validate(schema_of("lock", 1), written)
    assert Lock.from_document(written) == result.lock
    assert (
        route_table(
            result.lock,
            {
                result.lock.instances["x"].component.manifest: Manifest.from_document(
                    declared
                )
            },
        )
        is not None
    )


def test_pin_and_empty_base_refuse_as_document_invalid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = document()
    spec["network"]["routes"]["other.test"] = real(base={})
    path = tmp_path / "run-spec.json"
    path.write_text(json.dumps(spec))
    experiment = tmp_path / "experiment"
    Experiment.create(experiment)
    assert main(["run", "--plan", str(path), "-e", str(experiment), "--json"]) == 2
    output = json.loads(capsys.readouterr().out)["refusals"][0]
    assert output["code"] == "document_invalid"
    assert output["class"] == "validity"
    assert output["pointer"] == "/network/routes/other.test/base/port"


@pytest.mark.parametrize("field", ["id", "a/b", "/a~", "/a~2", "/~~01"])
def test_a_match_ignore_field_that_is_no_pointer_is_refused_at_its_pointer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    """The reader refuses a field without a leading `/` or with an invalid
    RFC 6901 escape (S6A A.3 Network)."""
    spec = document(match_ignore={"fields": ["/ok", field]})
    path = tmp_path / "run-spec.json"
    path.write_text(json.dumps(spec))
    experiment = tmp_path / "experiment"
    Experiment.create(experiment)
    assert main(["run", "--plan", str(path), "-e", str(experiment), "--json"]) == 2
    output = json.loads(capsys.readouterr().out)["refusals"][0]
    assert output["code"] == "document_invalid"
    assert output["class"] == "validity"
    assert output["pointer"] == "/network/routes/a.test/match_ignore/fields/1"


@pytest.mark.parametrize("field", ["/id", "/a/0", "/~0~1", "/~01", "/"])
def test_a_match_ignore_field_that_is_a_pointer_is_read(field: str) -> None:
    spec = document(match_ignore={"fields": [field]})
    RunSpec.from_document(spec)


def test_matching_leaves_out_the_member_each_field_points_to() -> None:
    """Matching decodes pointer escapes and ignores only the members those
    pointers select in the body (S7 7.12.3)."""
    from awere.network.replay import content, ignore_of

    spec = document(match_ignore={"fields": ["/id", "/a~1b/0"]})
    result = plan(
        RunSpec.from_document(spec),
        stub_resolver(a=manifest(version=1, network=[{"name": "a.test"}])),
        support=SPEC_SUPPORT,
        seed_source=lambda: 7,
    )
    assert result.lock is not None, result.refusals
    lock = Lock.from_document(result.lock.to_document())
    routes = cast(dict[str, Any], lock.network["routes"])
    ignore = ignore_of(routes["a.test"])
    authority = ("http", "a.test", 80)

    def digest(body: dict[str, Any]) -> str:
        return content(authority, "POST", "/", (), json.dumps(body).encode(), ignore)

    first = digest({"id": "x", "q": 1, "a/b": [7, 2]})
    assert digest({"id": "y", "q": 1, "a/b": [8, 2]}) == first
    assert digest({"q": 1, "a/b": [9, 2]}) == first
    assert digest({"id": "x", "q": 2, "a/b": [7, 2]}) != first
    assert digest({"id": "x", "q": 1, "a/b": [7, 3]}) != first


def _field_rule(field: str) -> dict[str, Any]:
    return {"field": field, "derived": {"key": "sub-key", "prefix": "p-"}}


@pytest.mark.parametrize("field", ["id", "a/b", "/a~", "/a~2", "/~~01"])
def test_a_substitution_field_that_is_no_pointer_is_refused_at_its_pointer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    """S6A and S9 9.8 require the run spec reader to reject an invalid
    RFC 6901 pointer at the substitution rule's `field`."""
    spec = document(substitutions=[_field_rule("/ok"), _field_rule(field)])
    path = tmp_path / "run-spec.json"
    path.write_text(json.dumps(spec))
    experiment = tmp_path / "experiment"
    Experiment.create(experiment)
    assert main(["run", "--plan", str(path), "-e", str(experiment), "--json"]) == 2
    output = json.loads(capsys.readouterr().out)["refusals"][0]
    assert output["code"] == "document_invalid"
    assert output["class"] == "validity"
    assert output["pointer"] == "/network/routes/a.test/substitutions/1/field"


@pytest.mark.parametrize("version", [1])
def test_both_readers_refuse_a_substitution_field_that_is_no_pointer(
    version: int,
) -> None:
    spec = document(version)
    result = plan(
        RunSpec.from_document(spec),
        stub_resolver(a=manifest(version=1, network=[{"name": "a.test"}])),
        support=SPEC_SUPPORT,
        seed_source=lambda: 7,
    )
    assert result.lock is not None, result.refusals
    lock: Any = result.lock.to_document()
    for reader, doc in ((RunSpec.from_document, spec), (Lock.from_document, lock)):
        doc["network"]["routes"]["a.test"]["substitutions"] = [_field_rule("/a~2")]
        with pytest.raises(DeclarationError) as caught:
            reader(doc)
        assert caught.value.pointer == "/network/routes/a.test/substitutions/0/field"


@pytest.mark.parametrize("field", ["/id", "/items/*/name", "/~0~1", "/~01", "/"])
def test_a_substitution_field_that_is_a_pointer_is_read(field: str) -> None:
    RunSpec.from_document(document(substitutions=[_field_rule(field)]))


def _body_need(pointer: str) -> dict[str, Any]:
    return {
        "name": "api",
        "position": {"body": pointer},
        "placeholder": {"environment": "API_KEY"},
    }


@pytest.mark.parametrize("pointer", ["/a~", "/a~2", "/~~01", "/a/~x"])
def test_a_manifest_body_position_that_is_no_pointer_is_refused_when_read(
    pointer: str,
) -> None:
    """S9 9.8: a credential's `{"body": POINTER}` is an RFC 6901 pointer of at least one
    step; the manifest reader refuses an escape that is none, at the member's pointer,
    and planning refuses the manifest (`manifest_invalid`)."""
    declared = manifest(
        version=1, network=[{"name": "a.test", "credentials": [_body_need(pointer)]}]
    )
    with pytest.raises(DeclarationError) as caught:
        Manifest.from_document(declared)
    assert caught.value.pointer == "/network/0/credentials/0/position/body"
    result = plan(
        RunSpec.from_document(document()),
        stub_resolver(a=declared),
        support=SPEC_SUPPORT,
        seed_source=lambda: 7,
    )
    refused = [r for r in result.refusals if r.code == "manifest_invalid"]
    assert len(refused) == 1
    assert "/network/0/credentials/0/position/body" in refused[0].why


@pytest.mark.parametrize("pointer", ["/token", "/a/0", "/~0~1", "/~01", "/"])
def test_a_manifest_body_position_that_is_a_pointer_is_read(pointer: str) -> None:
    Manifest.from_document(
        manifest(
            version=1,
            network=[{"name": "a.test", "credentials": [_body_need(pointer)]}],
        )
    )
