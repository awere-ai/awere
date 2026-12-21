"""JSON -> Python -> JSON is byte-equal, and generation is a fixed point.

For every valid document D of the corpus, exporting the generated classes gives
`canonical(D)`, so the digest is equal, and generating from that export gives the same
module text. The corpus: every valid document of `spec/vectors/schema-1.json`, the
built-in package `spec/schema/awere/`, the JSON examples of `spec/schema/README.md`,
the framework's test schema packages, and a constructed document per row of the
mapping and description tables.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

import awere_sdk as sdk
from awere_sdk._authoring.generate import generate_module
from awere_sdk._lang.document import SchemaDocumentError, schema_from_value
from awere_sdk._schemas import root_of
from awere_sdk.canonical import canonical_bytes

REPOSITORY = Path(__file__).resolve().parents[3]
SPEC = REPOSITORY / "spec"


def _valid(document: object) -> bool:
    try:
        schema_from_value(document)  # type: ignore[arg-type]
    except (SchemaDocumentError, ValueError, TypeError, KeyError):
        return False
    return True


def _vector_documents() -> list[tuple[str, Any]]:
    vectors = json.loads((SPEC / "vectors" / "schema-1.json").read_text())
    found = [(f"vectors/schemas/{name}", d) for name, d in vectors["schemas"].items()]
    for case in vectors["cases"]:
        spec = case["input"]
        if spec["kind"] == "load" and case["expected"] == {"ok": True}:
            found.append((f"vectors/{case['name']}", spec["document"]))
    return found


def _package_documents(directory: Path, label: str) -> list[tuple[str, Any]]:
    return [
        (f"{label}/{path.name}", json.loads(path.read_text()))
        for path in sorted(directory.glob("schemas/*.json"))
    ]


def _readme_documents() -> list[tuple[str, Any]]:
    text = (SPEC / "schema" / "README.md").read_text()
    found = []
    for index, block in enumerate(re.findall(r"```json\n(.*?)```", text, re.DOTALL)):
        try:
            document = json.loads(block)
        except ValueError:
            continue
        if isinstance(document, dict) and document.get("format") == "awere.schema":
            found.append((f"README/{index}", document))
    return found


def _doc(
    name: str, root: object = None, types: object = None, **more: Any
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "format": "awere.schema",
        "format_version": 1,
        "id": f"rt.{name}",
        "version": "1.0",
        "types": types or {},
    }
    if root is not None:
        document["root"] = root
    document.update(more)
    return document


_CONSTRUCTED = [
    _doc(
        "name",
        {"type": "S"},
        {
            "S": {
                "type": "struct",
                "fields": {
                    "mro": {"type": "int"},
                    "mro_": {"type": "int"},
                    "to_json": {"type": "int"},
                    "from_json": {"type": "int"},
                },
            }
        },
    ),
    _doc("bool", {"type": "bool"}),
    _doc("int", {"type": "int", "min": -3, "max": 9}),
    _doc("float", {"type": "float", "min": 0.5, "max": 1e300}),
    _doc("number", {"type": "number", "min": 1, "max": 2.5}),
    _doc(
        "string",
        {"type": "string", "min_length": 1, "max_length": 8, "pattern": "[a-z]+"},
    ),
    _doc("any", {"type": "any"}),
    _doc("enum-inline", {"type": "enum", "values": ["a", "b"]}),
    _doc(
        "enum-named",
        {"type": "Level"},
        {"Level": {"type": "enum", "values": ["x", "y"]}},
    ),
    _doc("list", {"type": "list", "of": {"type": "int"}, "max_length": 3}),
    _doc("set", {"type": "set", "of": {"type": "string", "min_length": 1}}),
    _doc(
        "set-enum",
        {"type": "set", "of": {"type": "Tag"}},
        {"Tag": {"type": "enum", "values": ["p", "q"]}},
    ),
    _doc("map", {"type": "map", "of": {"type": "list", "of": {"type": "bool"}}}),
    _doc("object", {"type": "object", "media_types": ["image/png", "text/plain"]}),
    _doc(
        "struct-named",
        {"type": "S"},
        {
            "S": {
                "type": "struct",
                "fields": {
                    "required": {"type": "int"},
                    "optional": {"type": "string", "optional": True},
                    "defaulted": {"type": "int", "optional": True, "default": 3},
                    "flag": {"type": "bool", "optional": True, "default": False},
                    "ratio": {"type": "float", "optional": True, "default": 0.25},
                    "items": {
                        "type": "list",
                        "of": {"type": "int"},
                        "optional": True,
                        "default": [],
                    },
                    "tags": {
                        "type": "set",
                        "of": {"type": "string"},
                        "optional": True,
                        "default": [],
                    },
                    "table": {
                        "type": "map",
                        "of": {"type": "int"},
                        "optional": True,
                        "default": {},
                    },
                    "loose": {"type": "any", "optional": True},
                    "loose_default": {
                        "type": "any",
                        "optional": True,
                        "default": {"a": [1, None]},
                    },
                    "picked": {
                        "type": "enum",
                        "values": ["a", "b"],
                        "optional": True,
                        "default": "b",
                    },
                    "nested": {"type": "S", "optional": True},
                },
            }
        },
    ),
    _doc(
        "struct-inline",
        {
            "type": "struct",
            "description": "An inline root.",
            "fields": {
                "usage": {
                    "type": "struct",
                    "description": "Its usage.",
                    "fields": {"n": {"type": "int"}},
                },
                "parts": {
                    "type": "list",
                    "of": {
                        "type": "union",
                        "by": "kind",
                        "variants": {
                            "text": {"fields": {"text": {"type": "string"}}},
                            "image": {
                                "fields": {
                                    "ref": {
                                        "type": "object",
                                        "media_types": ["image/png"],
                                    }
                                }
                            },
                        },
                    },
                },
            },
        },
    ),
    _doc(
        "union-named",
        {"type": "U", "description": "the root"},
        {
            "U": {
                "type": "union",
                "by": "tag",
                "description": "A union.",
                "common": {"at": {"type": "int", "description": "When."}},
                "variants": {
                    "one": {"fields": {}, "description": "The first."},
                    "two_words": {"fields": {"n": {"type": "int"}}},
                },
            }
        },
    ),
    _doc(
        "names",
        {"type": "None"},
        {
            "None": {
                "type": "struct",
                "fields": {
                    "class": {"type": "True"},
                    "encode": {"type": "int"},
                    "list": {"type": "Literal"},
                },
            },
            "True": {"type": "string"},
            "Literal": {"type": "enum", "values": ["l"]},
        },
    ),
    _doc(
        "descriptions",
        {
            "type": "list",
            "of": {"type": "Tag", "description": "a tag"},
            "description": "tags",
        },
        {"Tag": {"type": "string", "pattern": "[a-z]{1,8}", "description": "One tag."}},
        description="The document.",
    ),
    _doc(
        "library",
        None,
        {"A": {"type": "int"}, "B": {"type": "struct", "fields": {"a": {"type": "A"}}}},
    ),
    # Python names that would collide are told apart.
    _doc(
        "attribute-clash",
        {"type": "T"},
        {
            "T": {
                "type": "struct",
                "fields": {
                    "class": {"type": "int"},
                    "class_": {"type": "int"},
                    "class__": {"type": "string", "optional": True},
                    "int": {"type": "int", "optional": True, "default": 1},
                    "int_": {"type": "bool"},
                },
            }
        },
    ),
    _doc(
        "variant-clash",
        {"type": "U"},
        {
            "U": {
                "type": "union",
                "by": "kind",
                "common": {"class": {"type": "int"}},
                "variants": {
                    "a": {"fields": {"class_": {"type": "string"}}},
                    "b": {
                        "fields": {"list": {"type": "int"}, "list_": {"type": "int"}}
                    },
                },
            },
            "UA": {"type": "struct", "fields": {}},
        },
    ),
    _doc(
        "type-clash",
        {"type": "M"},
        {
            "M": {
                "type": "struct",
                "fields": {
                    "usage": {"type": "struct", "fields": {"n": {"type": "int"}}},
                    "other": {"type": "MUsage"},
                },
            },
            "MUsage": {"type": "string"},
        },
    ),
    _doc(
        "unreachable",
        {"type": "int"},
        {"Extra": {"type": "struct", "fields": {"x": {"type": "string"}}}},
    ),
]


def _corpus() -> list[Any]:
    found = (
        _vector_documents()
        + _package_documents(SPEC / "schema" / "awere", "builtin")
        + _readme_documents()
        + [(f"constructed/{d['id']}", d) for d in _CONSTRUCTED]
    )
    for package in sorted((REPOSITORY / "tests" / "support").glob("*/*schemas*")):
        if (package / "awere-schema-package.json").is_file():
            found += _package_documents(package, str(package.relative_to(REPOSITORY)))
    return [
        pytest.param(document, id=name) for name, document in found if _valid(document)
    ]


def _load(text: str, directory: Path, name: str) -> Any:
    path = directory / f"{name}.py"
    path.write_text(text, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


_COUNTER = iter(range(1_000_000))


@pytest.mark.parametrize("document", _corpus())
def test_round_trip_is_byte_equal_and_a_fixed_point(
    document: Any, tmp_path: Path
) -> None:
    text = generate_module([document])
    name = f"_roundtrip_{next(_COUNTER)}"
    try:
        module = _load(text, tmp_path, name)
        handle = root_of(module.SCHEMA)
        assert handle is not None
        exported = handle.document()
        assert canonical_bytes(exported) == canonical_bytes(document)
        assert handle.digest == handle.source_digest
        assert generate_module([exported]) == text
    finally:
        sys.modules.pop(name, None)


def test_the_corpus_is_large() -> None:
    assert len(_corpus()) > 80


def test_null_and_absent_values_of_any_fields_round_trip(tmp_path: Path) -> None:
    """A generated module keeps JSON null and absence apart in `any` fields: None
    is null, `sdk.ABSENT` an optional field left out."""
    document = _doc(
        "any-values",
        {"type": "S"},
        {
            "Blob": {"type": "any"},
            "S": {
                "type": "struct",
                "fields": {
                    "req": {"type": "any"},
                    "opt": {"type": "any", "optional": True},
                    "named": {"type": "Blob", "optional": True},
                    "dflt": {"type": "any", "optional": True, "default": 1},
                },
            },
        },
    )
    text = generate_module([document])
    assert "    opt: _sdk.JsonValue | _sdk.Absent = _sdk.ABSENT\n" in text
    assert "    named: Blob | _sdk.Absent = _sdk.ABSENT\n" in text
    name = f"_roundtrip_{next(_COUNTER)}"
    try:
        module = _load(text, tmp_path, name)
        for value in (
            b'{"req":null}',
            b'{"dflt":null,"named":null,"opt":null,"req":null}',
            b'{"named":[null],"opt":{"k":null},"req":false}',
        ):
            assert module.S.decode(value).encode() == value
        bare = module.S.decode(b'{"req":null}')
        assert bare.req is None and bare.opt is module._sdk.ABSENT
        assert bare.dflt == 1
    finally:
        sys.modules.pop(name, None)


def test_inherited_method_is_not_a_schema_default() -> None:
    @sdk.schema(id="rt.method", version="1.0")
    class Method(sdk.Struct):
        mro: int

    assert Method(mro=3).to_json() == {"mro": 3}
