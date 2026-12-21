"""Schema documents of the SDK's schema classes, and the `awere schema` command."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any, cast

import awere_sdk as sdk
import pytest
from awere_sdk._schemas import root_of
from awere_sdk.canonical import canonical_bytes

from awere.cli import main
from tests.support.releases import write_release

ROOT = Path(__file__).parents[2]
SPEC_SCHEMAS = ROOT / "spec" / "schema"
GENERATED = (
    ROOT
    / "packages"
    / "awere-sdk"
    / "src"
    / "awere_sdk"
    / "_wire"
    / "host_protocol_1.py",
)

SMALL = {
    "format": "awere.schema",
    "format_version": 1,
    "id": "t.small",
    "version": "1.0",
    "root": {"type": "Small"},
    "types": {
        "Small": {
            "type": "struct",
            "fields": {
                "n": {"type": "int"},
                "tag": {"type": "string", "optional": True, "default": "x"},
            },
        }
    },
}


def write(path: Path, document: object) -> Path:
    path.write_bytes(canonical_bytes(document))
    return path


def test_the_sdk_has_no_public_schema_module() -> None:
    """`awere_sdk.schema` is the decorator only;
    the SDK reads, digests and validates documents internally. Authors validate
    through schema classes, or with `awere schema validate`."""
    assert importlib.util.find_spec("awere_sdk.schema") is None
    assert callable(sdk.schema)


@sdk.schema(id="t.small", version="1.0")
class Small(sdk.Struct):
    n: int
    tag: str = "x"


def test_a_schema_class_validates_and_awere_validates_its_exported_document(
    tmp_path: Path,
) -> None:
    """A schema class validates its values when they are built and decoded; the
    document the SDK exports is one that `awere schema validate` reads the same way."""
    assert Small.decode(b'{"n":1}') == Small(n=1, tag="x")
    with pytest.raises(sdk.SchemaError) as caught:
        Small.decode(b'{"n":"one"}')
    assert caught.value.pointer == "/n"
    handle = root_of(Small)
    assert handle is not None
    document = handle.document()
    assert (
        handle.digest
        == "sha256:" + hashlib.sha256(canonical_bytes(document)).hexdigest()
    )
    package = tmp_path / "t"
    write_release(package, "t", [document])
    value = write(tmp_path / "value.json", {"n": "one"})
    assert main(["schema", "validate", str(package), "t.small", "1.0", str(value)]) == 1


def test_generated_code_imports_only_the_public_modules_and_the_wire_runtime() -> None:
    """Every generated binding of the repository is built on `awere_sdk` (the schema
    classes), or on the schema language's wire module, and nothing else of the SDK."""
    assert len(GENERATED) == 1
    for path in GENERATED:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        modules = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        } | {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        assert modules <= {
            "__future__",
            "dataclasses",
            "typing",
            "awere_sdk",
            "awere_sdk._lang.wire",
        }, path


# The command --------------------------------------------------------------------------


def lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_check_reports_each_document_and_a_directory_of_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(tmp_path / "a.json", SMALL)
    write(tmp_path / "b.json", {**SMALL, "version": "x"})
    (tmp_path / "c.json").write_text("{", encoding="utf-8")
    assert main(["schema", "check", str(tmp_path / "a.json"), "--json"]) == 0
    ((only,),) = [cast(list[Any], doc["documents"]) for doc in lines(capsys)]
    assert only["ok"] is True and only["id"] == "t.small" and only["types"] == 1
    assert (
        only["digest"] == "sha256:" + hashlib.sha256(canonical_bytes(SMALL)).hexdigest()
    )
    assert (
        main(["schema", "check", *map(str, sorted(tmp_path.glob("*.json"))), "--json"])
        == 1
    )
    (found,) = [cast(list[Any], doc["documents"]) for doc in lines(capsys)]
    assert [(Path(str(e["path"])).name, e["ok"]) for e in found] == [
        ("a.json", True),
        ("b.json", False),
        ("c.json", False),
    ]
    assert found[1]["pointer"] == "/version"
    assert main(["schema", "check", str(tmp_path / "nothing")]) == 1
    capsys.readouterr()
    empty = tmp_path / "empty"
    empty.mkdir()
    assert main(["schema", "check", str(empty)]) == 2
    assert (
        main(
            [
                "schema",
                "check",
                *map(str, sorted((SPEC_SCHEMAS / "awere/schemas").glob("*.json"))),
            ]
        )
        == 0
    )
    assert "host-protocol-1.0.json: ok: awere.host-protocol 1.0" in (
        capsys.readouterr().out
    )


def package_of(tmp_path: Path, document: dict[str, Any] = SMALL) -> Path:
    """A release source `t` holding `document`."""
    return write_release(tmp_path / "package", "t", [document])


def test_validate_checks_a_value_against_a_type(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `schema validate` selects a schema by release directory, id and version.
    schema = [str(package_of(tmp_path)), "t.small", "1.0"]
    value = tmp_path / "value.json"
    value.write_text('{"n": 1}', encoding="utf-8")
    assert main(["schema", "validate", *schema, str(value), "--json"]) == 0
    assert lines(capsys) == [
        {
            "format": "awere.cli.schema-validate",
            "version": 1,
            "ok": True,
        }
    ]
    value.write_text('{"n": "1"}', encoding="utf-8")
    assert main(["schema", "validate", *schema, str(value), "--json"]) == 1
    (event,) = lines(capsys)
    assert event["ok"] is False and event["pointer"] == "/n"
    assert main(["schema", "validate", *schema, str(value), "--type", "Nope"]) == 2
    assert "name a type the schema defines" in capsys.readouterr().err
    assert main(["schema", "validate", *schema, str(tmp_path / "none")]) == 2
    capsys.readouterr()
    package = schema[0]
    assert main(["schema", "validate", package, "t.other", "1.0", str(value)]) == 2
    assert "schema_unusable" in capsys.readouterr().err
    assert main(["schema", "validate", package, "u.small", "1.0", str(value)]) == 2
    assert "schema_unusable" in capsys.readouterr().err
    assert (
        main(["schema", "validate", str(tmp_path), "t.small", "1.0", str(value)]) == 2
    )
    assert "release_invalid" in capsys.readouterr().err


def test_validate_checks_several_values_and_names_the_first_invalid_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    package = str(package_of(tmp_path))
    values = []
    for name, text in (("a", '{"n": 1}'), ("b", '{"n": "1"}'), ("c", "{}")):
        values.append(tmp_path / f"{name}.json")
        values[-1].write_text(text, encoding="utf-8")
    good = [package, "t.small", "1.0", str(values[0]), "t.small", "1.0"]
    assert main(["schema", "validate", *good, str(values[0]), "--json"]) == 0
    assert lines(capsys)[0]["ok"] is True
    words = [*good, str(values[1]), "t.small", "1.0", str(values[2])]
    assert main(["schema", "validate", *words, "--json"]) == 1
    (event,) = lines(capsys)
    assert event["value"] == str(values[1]) and event["pointer"] == "/n"
    assert main(["schema", "validate", *words]) == 1
    assert capsys.readouterr().out.startswith(f"{values[1]}: invalid at /n")
    assert main(["schema", "validate", *words[:-1]]) == 64
    assert "ID VERSION VALUE" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("name", "type_name", "value", "pointer"),
    [
        (
            "network-package",
            "NetworkPackage",
            {
                "format": "awere.network-package",
                "version": 1,
                "package": "site",
                "image": {"digest": "sha256:" + "0" * 64},
                "names": ["site.test"],
                "ports": [{"port": 8080, "protocol": "http"}],
                "start": ["server"],
                "readiness": {"port": 8080, "path": "/", "timeout": "1"},
                "concurrency": 1025,
            },
            "/concurrency",
        ),
        ("containment-report", "Probe", {"id": "test", "result": "skipped"}, "/result"),
        (
            "directory-tree",
            "Node",
            {"kind": "fifo", "name": "fifo", "mode": 512},
            "/mode",
        ),
        (
            "directory-tree",
            "Node",
            {
                "kind": "file",
                "name": "file",
                "mode": 512,
                "object": {
                    "digest": "sha256:" + "0" * 64,
                    "size": 1,
                    "media_type": "text/plain",
                },
            },
            "/mode",
        ),
        (
            "directory-tree",
            "DirectoryTree",
            {"format": "awere.directory-tree", "version": 1, "mode": 512, "nodes": []},
            "/mode",
        ),
    ],
)
def test_published_schemas_refuse_out_of_contract_values(
    name, type_name, value, pointer
) -> None:
    from awere.base.schema import ValidationError, validate
    from tests.support.format_schemas import schema_of

    with pytest.raises(ValidationError) as error:
        validate(schema_of(name), value, type_name)
    assert error.value.pointer == pointer


def test_containment_report_profiles_have_typed_results() -> None:
    from awere.base.schema import ValidationError, validate
    from tests.support.format_schemas import schema_of

    digest = "sha256:" + "0" * 64
    report = {
        "format": "awere.containment-report",
        "version": 1,
        "suite": digest,
        "level": "L2",
        "backend": "test",
        "backends": {"test": {"version": "", "kernel": "", "lsm": []}},
        "profiles": {},
        "gpu_mounts": [],
        "probes": [],
    }
    schema = schema_of("containment-report")
    validate(schema, report)
    report.update(image=digest, profiles={digest: "passed"})
    validate(schema, report)
    report["profiles"] = {digest: "unknown"}
    with pytest.raises(ValidationError) as error:
        validate(schema, report)
    assert error.value.pointer == f"/profiles/{digest}"


def test_gpu_containment_report_vector() -> None:
    from awere.base.schema import ValidationError, validate
    from tests.support.format_schemas import schema_of

    vector = json.loads((ROOT / "spec/vectors/containment-report-1.json").read_bytes())
    report = vector["report"]
    schema = schema_of("containment-report")
    validate(schema, report)
    covers = set(vector["gpu_covers"])
    assert covers.isdisjoint(vector["without_nv"])
    assert covers <= set(vector["with_nv"])
    assert report["gpu_mounts"] == sorted(
        set(vector["with_nv"]) - set(vector["without_nv"]) - covers
    )
    report["gpu_mounts"] = ["relative"]
    with pytest.raises(ValidationError) as error:
        validate(schema, report)
    assert error.value.pointer == "/gpu_mounts/0"
