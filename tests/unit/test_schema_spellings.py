"""The schema language refuses spellings that carry no meaning (S0 0.6).
These include `"optional": false`, `"default": null`, `"description": ""` and an
empty `"common": {}`. Every strict reader goes through the one loader, so `awere
schema check` and `awere install` refuse them at the member, with the fix "omit it";
the loader's own cases are vectors of `spec/vectors/schema-1.json`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from awere.base.canonical import JsonValue
from awere.base.schema import SchemaDocumentError, schema_from_value
from awere.cli import main
from tests.support.releases import write_release
from tests.support.schema_packages import schema

STRUCT = {"type": "struct", "fields": {"a": {"type": "int", "optional": False}}}
CASES = [
    pytest.param({"root": STRUCT}, "/root/fields/a/optional", id="optional-false"),
    pytest.param(
        {
            "root": {
                "type": "struct",
                "fields": {"a": {"type": "any", "optional": True, "default": None}},
            }
        },
        "/root/fields/a/default",
        id="default-null",
    ),
    pytest.param({"description": ""}, "/description", id="empty-description"),
    pytest.param(
        {
            "root": {
                "type": "union",
                "by": "kind",
                "common": {},
                "variants": {"a": {"fields": {}}},
            }
        },
        "/root/common",
        id="empty-common",
    ),
]


@pytest.mark.parametrize(("change", "pointer"), CASES)
def test_the_loader_refuses_the_member_with_the_fix_omit_it(
    change: dict[str, Any], pointer: str
) -> None:
    with pytest.raises(SchemaDocumentError) as refused:
        schema_from_value(cast(JsonValue, schema("example.t", **change)))
    assert refused.value.pointer == pointer
    assert refused.value.fix == "omit it" and refused.value.reason.endswith("omit it")


@pytest.mark.parametrize(("change", "pointer"), CASES)
def test_schema_check_and_install_refuse_it(
    change: dict[str, Any],
    pointer: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    document = schema("example.t", **change)
    release = write_release(tmp_path / "release", "example", [document])
    manifest = release / "awere-release.json"
    indexed = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**indexed, "components": {}, "schemas": []}))
    assert main(["schema", "check", str(release), "--json"]) == 1
    assert pointer in capsys.readouterr().out
    experiment = tmp_path / "study"
    assert main(["init", str(experiment)]) == 0
    capsys.readouterr()
    status = main(["install", str(release), "-e", str(experiment), "--json"])
    shown = capsys.readouterr().out
    assert status == 2, shown
    refusal = json.loads(shown)["refusals"][0]
    assert pointer in json.dumps(refusal) and "omit it" in json.dumps(refusal)
