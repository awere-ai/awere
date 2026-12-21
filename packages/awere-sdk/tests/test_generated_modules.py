"""The SDK's generated modules are what its development script writes from the built-in
schema package `spec/schema/awere/`."""

import importlib.util
from pathlib import Path

import awere_sdk.dynamic_instances as dynamic
from awere_sdk import _probe_schemas
from awere_sdk._schemas import root_of

TOOL = Path(__file__).resolve().parents[1] / "tools" / "generate_modules.py"


def test_the_generated_modules_are_current() -> None:
    spec = importlib.util.spec_from_file_location("_generate_modules", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main(["--check"]) == 0, (
        "run packages/awere-sdk/tools/generate_modules.py"
    )


def test_the_generated_classes_export_the_built_in_documents() -> None:
    handles = [dynamic.SCHEMA] + [
        value
        for name, value in vars(_probe_schemas).items()
        if name.endswith("_SCHEMA")
    ]
    assert len(handles) == 8
    for handle in handles:
        found = root_of(handle)
        assert found is not None and found.source_digest is not None
        assert found.digest == found.source_digest, found.id


def test_dynamic_instance_values() -> None:
    added = dynamic.DynamicInstance.decode(
        b'{"kind":"added","instance":"agents-1","name":"a"}'
    )
    assert added == dynamic.DynamicInstanceAdded(instance="agents-1", name="a")
    request = dynamic.DynamicInstanceAdd(group="agents", config={"x": 1})
    assert request.encode() == b'{"config":{"x":1},"group":"agents","kind":"add"}'


def test_the_public_modules_name_their_surface() -> None:
    """`__all__` is the public surface of a public module (API stability policy)."""
    import awere_sdk.probe as probe

    assert set(dynamic.__all__) == {
        "DynamicInstance",
        "DynamicInstanceAdd",
        "DynamicInstanceAdded",
        "DynamicInstanceRefused",
        "DynamicInstanceRemove",
        "DynamicInstanceRemoved",
        "SCHEMA",
    }
    assert probe.__all__ == ["Probe", "ProbeState"]


def test_any_members_of_generated_documents_are_json_values() -> None:
    """An `any` member is typed `JsonValue`, as in the schema classes, not `object`."""
    import json
    import typing

    import awere_sdk
    from awere_sdk._authoring.wire_generate import generate_bindings
    from awere_sdk._lang.document import parse_schema
    from awere_sdk._runs import cli_1
    from awere_sdk._wire import host_protocol_1
    from awere_sdk.canonical import JsonValue

    assert awere_sdk.JsonValue is JsonValue
    schema = parse_schema(
        json.dumps(
            {
                "format": "awere.schema",
                "format_version": 1,
                "id": "t.any",
                "version": "1.0",
                "root": {"type": "any"},
                "types": {
                    "Box": {
                        "type": "struct",
                        "fields": {
                            "a": {"type": "any"},
                            "b": {"type": "any", "optional": True},
                            "c": {"type": "list", "of": {"type": "any"}},
                        },
                    }
                },
            }
        ).encode()
    )
    text = generate_bindings(schema, "t.any-1.0.json")
    assert "a: _schema.JsonValue\n" in text
    assert "b: _schema.JsonValue = None\n" in text
    assert "c: tuple[_schema.JsonValue, ...]\n" in text
    assert "object" not in text.replace("ObjectReference", "")
    for module in (cli_1, host_protocol_1):
        classes = [
            value
            for value in vars(module).values()
            if isinstance(value, type) and hasattr(value, "_schema_key")
        ]
        assert classes
        for cls in classes:
            for name, hint in typing.get_type_hints(cls, vars(module)).items():
                assert hint is not object, f"{cls.__name__}.{name}"
    assert typing.get_type_hints(cli_1.Attempt, vars(cli_1))["start"] == JsonValue
