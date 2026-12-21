"""``spec/vectors/schema-1.json`` reproduces through the reference implementation."""

from __future__ import annotations

from typing import cast

import pytest

from awere.base.canonical import JsonValue
from awere.base.schema import (
    SchemaDocumentError,
    ValidationError,
    find_objects,
    schema_digest,
    schema_from_value,
    validate,
)
from awere.base.schema.compat import SchemaRef, is_compatible, minor_evolution_problem
from awere.base.schema.iregexp import IRegexpError, compile_iregexp
from tests.support.vectors import VectorCase, load_vector_cases, load_vector_document

_FILES = ("schema-1.json",)


def _schemas(filename: str) -> dict[str, object]:
    documents = load_vector_document(filename)["schemas"]
    assert isinstance(documents, dict)
    return documents


def _run(spec: dict[str, object], schemas: dict[str, object]) -> object:
    match spec["kind"]:
        case "validate":
            name, type_name = spec["schema"], spec.get("type")
            assert isinstance(name, str) and isinstance(type_name, (str, type(None)))
            schema = schema_from_value(cast(JsonValue, schemas[name]))
            try:
                return {
                    "ok": validate(schema, cast(JsonValue, spec["value"]), type_name)
                }
            except ValidationError as error:
                return {"error": error.pointer}
        case "objects":
            name, type_name = spec["schema"], spec.get("type")
            assert isinstance(name, str) and isinstance(type_name, (str, type(None)))
            schema = schema_from_value(cast(JsonValue, schemas[name]))
            try:
                found = find_objects(schema, cast(JsonValue, spec["value"]), type_name)
            except ValidationError as error:
                return {"error": error.pointer}
            return {"ok": [[pointer, reference] for pointer, reference in found]}
        case "load":
            try:
                schema_from_value(cast(JsonValue, spec["document"]))
            except SchemaDocumentError as error:
                return {"error": error.pointer}
            return {"ok": True}
        case "compatible":
            sender, receiver = spec["sender"], spec["receiver"]
            assert isinstance(sender, list) and isinstance(receiver, list)
            return is_compatible(SchemaRef.parse(*sender), SchemaRef.parse(*receiver))
        case "evolution":
            older = schema_from_value(
                cast(JsonValue, schemas[cast(str, spec["older"])])
            )
            newer = schema_from_value(
                cast(JsonValue, schemas[cast(str, spec["newer"])])
            )
            problem = minor_evolution_problem(older, newer)
            return (
                {"ok": True}
                if problem is None
                else {"error": problem.partition(":")[0]}
            )
        case "digest":
            return schema_digest(cast(JsonValue, spec["document"]))
        case "match":
            pattern, value = spec["pattern"], spec["value"]
            assert isinstance(pattern, str) and isinstance(value, str)
            try:
                return {"ok": compile_iregexp(pattern).fullmatch(value)}
            except IRegexpError:
                return {"error": "refused"}
    raise AssertionError(f"unknown operation {spec['kind']!r}")


def _same(actual: object, expected: object) -> bool:
    """Equality that tells integers, floats and booleans apart, and -0.0 from 0.0."""
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _same(actual[key], expected[key]) for key in actual
        )
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _same(a, e) for a, e in zip(actual, expected, strict=True)
        )
    if isinstance(actual, float) and isinstance(expected, float):
        return repr(actual) == repr(expected)
    return actual == expected


@pytest.mark.parametrize(
    ("filename", "case"),
    [
        pytest.param(filename, case, id=f"{filename[:-5]}:{case.name}")
        for filename in _FILES
        for case in load_vector_cases(filename)
    ],
)
def test_schema_vector(filename: str, case: VectorCase) -> None:
    actual = _run(case.input, _schemas(filename))
    assert _same(actual, case.expected), (actual, case.expected)


@pytest.mark.parametrize("filename", _FILES)
def test_every_vector_schema_loads(filename: str) -> None:
    for document in _schemas(filename).values():
        schema_from_value(cast(JsonValue, document))


def test_the_vectors_cover_every_feature_and_refusal() -> None:
    names = {case.name for case in load_vector_cases("schema-1.json")}
    for prefix in (
        "by-",
        "int-",
        "float-",
        "number-",
        "string-length",
        "list-",
        "set-",
        "map-",
        "pattern-",
        "scalar-",
        "inline-",
        "named-",
        "load-removed-type-",
        "load-format-",
        "load-by-",
        "load-set-element-",
        "load-reference-with-",
        "load-inline-",
        "load-object-",
        "load-pattern-refused-",
        "match-refused-",
        "match-",
        "digest-",
    ):
        assert any(name.startswith(prefix) for name in names), prefix
