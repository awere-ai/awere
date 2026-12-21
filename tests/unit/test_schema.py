"""The schema language, validator, compatibility rule and generated bindings."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import awere_sdk as sdk
import pytest
from awere_sdk._schemas import root_of

from awere.base.canonical import JsonValue, parse_json_bytes, sha256_text
from awere.base.generated import host_protocol_1 as protocol
from awere.base.schema import (
    ObjectReference,
    SchemaDocumentError,
    ValidationError,
    find_objects,
    schema_digest,
    schema_from_value,
    validate,
)
from awere.base.schema.compat import SchemaRef, incompatibility, is_compatible
from awere.base.schema.model import Named, UnionDef, Version, parse_version
from tests.support.bindings import generate_bindings

_SCHEMA_DIRECTORY = (
    Path(__file__).resolve().parents[2] / "spec" / "schema" / "awere" / "schemas"
)
"""The documents of the built-in schema package `awere`, the normative ones."""
_DIGEST = "sha256:" + "0" * 64


def _document(name: str) -> JsonValue:
    return cast(JsonValue, parse_json_bytes((_SCHEMA_DIRECTORY / name).read_bytes()))


def _doc(types: Mapping[str, JsonValue], **members: JsonValue) -> dict[str, JsonValue]:
    root = members.get("root")
    if isinstance(root, str):  # the name of a type, for short
        members["root"] = {"type": root}
    return {
        "format": "awere.schema",
        "format_version": 1,
        "id": "t.doc",
        "version": "1.0",
        "types": types,
        **members,
    }


def _struct(**fields: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    return {"type": "struct", "fields": fields}


# Documents in spec/schema --------------------------------------------------------


@pytest.mark.parametrize(
    "name", sorted(path.name for path in _SCHEMA_DIRECTORY.glob("*.json"))
)
def test_schema_documents_load_and_have_their_canonical_digest(name: str) -> None:
    document = _document(name)
    assert isinstance(document, dict)
    assert document["format"] == "awere.schema"
    schema = schema_from_value(document)
    assert schema.digest == sha256_text(
        json.dumps(
            document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    )
    assert schema.digest == schema_digest(document)


def test_the_documents_in_spec_schema_are_exactly_the_normative_ones() -> None:
    """One schema package `awere` holds every built-in schema."""
    from awere.schemas.builtin import builtin_ids

    names = sorted(path.name for path in _SCHEMA_DIRECTORY.glob("*.json"))
    assert "host-protocol-1.0.json" in names
    assert "dynamic-instances-1.0.json" in names
    assert {schema_from_value(_document(name)).id for name in names} == builtin_ids()
    assert sorted(p.name for p in _SCHEMA_DIRECTORY.parent.parent.iterdir()) == [
        "README.md",
        "awere",
    ]


def test_host_protocol_schema_holds_the_envelope_and_every_message_kind() -> None:
    schema = schema_from_value(_document("host-protocol-1.0.json"))
    assert (schema.id, str(schema.version), schema.root) == (
        "awere.host-protocol",
        "1.0",
        Named("Message"),
    )
    union = schema.types["Message"]
    assert isinstance(union, UnionDef)
    assert sorted(union.variants) == sorted(
        [
            "advance",
            "advanced",
            "bye",
            "capture",
            "captured",
            "captured_ok",
            "close",
            "closed",
            "deliver",
            "emit",
            "evidence",
            "evidence_receipt",
            "failure",
            "heartbeat",
            "hello",
            "initialize",
            "initialized",
            "offer",
            "protocol_error",
            "refused",
            "restore",
            "restored",
            "credentials",
            "unavailable",
            "view",
            "want",
            "welcome",
        ]
    )
    assert sorted(union.common) == ["id", "instance", "re"]


# Versions -----------------------------------------------------------------------


def test_versions() -> None:
    assert parse_version("11.0") == Version(11, 0)
    assert str(parse_version("0.10")) == "0.10"
    for text in ("1", "1.", ".1", "01.0", "1.00", "a.b", "1.0.0", "-1.0", " 1.0"):
        with pytest.raises(ValueError):
            parse_version(text)


# Compatibility (S3 3.5) ----------------------------------------------------------


def test_compatibility_matches_the_rule_exhaustively() -> None:
    ids = ("p", "q")
    versions = [(a, b) for a in range(3) for b in range(4)]
    for sid in ids:
        for rid in ids:
            for a, b in versions:
                for c, d in versions:
                    sender = SchemaRef(sid, Version(a, b))
                    receiver = SchemaRef(rid, Version(c, d))
                    expected = sid == rid and a == c and b <= d
                    assert is_compatible(sender, receiver) is expected
                    assert (incompatibility(sender, receiver) is None) is expected


def test_incompatibility_says_what_to_do() -> None:
    sender = SchemaRef.parse("p", "1.4")
    receiver = SchemaRef.parse("p", "1.3")
    refusal = incompatibility(sender, receiver)
    assert refusal is not None
    assert "p 1.4" in refusal.stopped and "p 1.3" in refusal.stopped
    assert "minor" in refusal.why
    assert ">= 1.4" in refusal.fix
    major = incompatibility(SchemaRef.parse("p", "1.0"), SchemaRef.parse("p", "2.0"))
    assert major is not None and "major" in major.why
    other = incompatibility(SchemaRef.parse("p", "1.0"), SchemaRef.parse("q", "1.0"))
    assert other is not None and "converter" in other.fix


# Documents -----------------------------------------------------------------------


def test_documents_are_content_addressed_independent_of_member_order() -> None:
    first = _doc({"T": _struct(a={"type": "int"})})
    second = dict(reversed(list(first.items())))
    assert schema_digest(first) == schema_digest(second)
    changed = _doc({"T": _struct(a={"type": "float"})})
    assert schema_digest(changed) != schema_digest(first)
    assert schema_from_value(first).digest == schema_digest(first)


def test_schema_ids() -> None:
    for good in ("a", "awere.host-protocol", "awere_coding_protocol", "a:b-c"):
        schema_from_value(_doc({}, id=good))
    for bad in ("", " a", "a b", "-a", "é"):
        with pytest.raises(SchemaDocumentError):
            schema_from_value(_doc({}, id=bad))


def test_schema_reader_refuses_a_slash_in_the_id() -> None:
    with pytest.raises(SchemaDocumentError, match=r"^/id: not a schema id$"):
        schema_from_value(_doc({}, id="a:b/c"))


def test_variant_and_field_names_have_a_fixed_shape() -> None:
    with pytest.raises(SchemaDocumentError):
        schema_from_value(_doc({"T": _struct(**{"a-b": {"type": "int"}})}))
    union = {"type": "union", "variants": {"Bad": {"fields": {}}}}
    with pytest.raises(SchemaDocumentError):
        schema_from_value(_doc({"U": union}))


# Validator -----------------------------------------------------------------------


def _check(types: Mapping[str, JsonValue], name: str, value: Any) -> Any:
    return validate(schema_from_value(_doc(types)), value, name)


def test_validate_requires_a_type_name_without_a_root() -> None:
    schema = schema_from_value(_doc({"T": _struct(a={"type": "int"})}))
    with pytest.raises(ValueError):
        validate(schema, {"a": 1})
    assert validate(schema, {"a": 1}, "T") == {"a": 1}
    with pytest.raises(ValueError):
        validate(schema, {"a": 1}, "Nope")
    with pytest.raises(ValueError):
        validate(schema, {"a": 1}, "/root")


def test_validate_takes_the_root_by_default_or_as_a_location() -> None:
    schema = schema_from_value(
        _doc({}, root=_struct(a={"type": "int", "optional": True, "default": 2}))
    )
    assert validate(schema, {}) == {"a": 2}
    assert validate(schema, {"a": 1}, "/root") == {"a": 1}


def test_defaults_are_applied_and_do_not_alias_the_schema() -> None:
    types = {
        "T": _struct(
            a={"type": "int", "optional": True, "default": 3},
            b={"type": "list", "of": {"type": "int"}, "optional": True, "default": []},
            c={"type": "any", "optional": True},
        )
    }
    schema = schema_from_value(_doc(types))
    first = validate(schema, {}, "T")
    assert first == {"a": 3, "b": []}
    assert isinstance(first, dict)
    assert isinstance(first["b"], list)
    first["b"].append(1)
    assert validate(schema, {}, "T") == {"a": 3, "b": []}


def test_an_optional_field_without_a_default_stays_absent() -> None:
    types = {"T": _struct(c={"type": "any", "optional": True})}
    schema = schema_from_value(_doc(types))
    assert validate(schema, {}, "T") == {}
    assert validate(schema, {"c": None}, "T") == {"c": None}


def test_validation_accepts_the_canonical_decoders_output() -> None:
    types = {"T": _struct(f={"type": "float"}, i={"type": "int"})}
    decoded = parse_json_bytes(b'{"f":1.0,"i":1}')
    assert _check(types, "T", decoded) == {"f": 1.0, "i": 1}
    for text in (b'{"f":1,"i":1}', b'{"f":1.0,"i":1.0}', b'{"f":1e0,"i":1}'):
        value = parse_json_bytes(text)
        if text == b'{"f":1e0,"i":1}':
            assert _check(types, "T", value) == {"f": 1.0, "i": 1}
        else:
            with pytest.raises(ValidationError):
                _check(types, "T", value)


def test_strings_with_surrogates_are_refused() -> None:
    types = {"T": _struct(s={"type": "string"})}
    with pytest.raises(ValidationError):
        _check(types, "T", {"s": "\ud800"})


def test_deeply_nested_portable_values_are_refused_not_crashed() -> None:
    types = {"T": _struct(p={"type": "any"})}
    value: object = []
    for _ in range(sys.getrecursionlimit() * 2):
        value = [value]
    with pytest.raises(ValidationError):
        _check(types, "T", {"p": value})


def test_error_paths_follow_field_order() -> None:
    types = {"T": _struct(a={"type": "int"}, b={"type": "int"})}
    with pytest.raises(ValidationError) as caught:
        _check(types, "T", {"a": "x", "b": "y"})
    assert caught.value.pointer == "/a"


# The host-protocol starter -------------------------------------------------------


def _hello_value() -> dict[str, Any]:
    return {
        "body": {
            "declarations": {
                "ports": [
                    {
                        "direction": "in",
                        "name": "x",
                        "schema": {"id": "s", "version": "1.0"},
                    }
                ],
                "retry": "none",
            },
            "features": ["measured", "wake_on"],
            "implementation": {"name": "py", "version": "1"},
            "instance": "a",
            "limits": {
                "chunk_size": 65536,
                "evidence_window": 4,
                "frame_limit": 1 << 20,
            },
            "versions": {"1": {"minor_max": 0, "minor_min": 0}},
        },
        "id": 1,
        "instance": "a",
        "kind": "hello",
    }


def _protocol(value: Any) -> Any:
    schema = schema_from_value(_document("host-protocol-1.0.json"))
    return validate(schema, value)


def test_envelope_refuses_missing_and_extra_members() -> None:
    _protocol(_hello_value())
    for member in ("id", "instance", "kind", "body"):
        value = _hello_value()
        del value[member]
        with pytest.raises(ValidationError):
            _protocol(value)
    value = _hello_value()
    value["extra"] = 1
    with pytest.raises(ValidationError) as caught:
        _protocol(value)
    assert caught.value.pointer == "/extra"


def test_envelope_refuses_unknown_kinds_and_unknown_body_fields() -> None:
    value = _hello_value()
    value["kind"] = "advance"
    with pytest.raises(ValidationError):
        _protocol(value)
    value = _hello_value()
    body = value["body"]
    assert isinstance(body, dict)
    body["from_a_later_minor"] = 1
    with pytest.raises(ValidationError) as caught:
        _protocol(value)
    assert caught.value.pointer == "/body/from_a_later_minor"


def test_hello_defaults_are_applied_to_declarations() -> None:
    result = _protocol(_hello_value())
    assert isinstance(result, dict)
    declarations = result["body"]["declarations"]
    assert declarations["category"] == "causal"
    assert declarations["lookahead"] == 0
    # An omitted `deterministic` is false, as in the manifest (S2 2.3).
    assert declarations["deterministic"] is False
    assert "role" not in declarations
    assert declarations["ports"][0]["role"] == "data"
    assert "re" not in result
    assert "token" not in result["body"]


def test_lookahead_is_ticks_and_never_a_float() -> None:
    """`Ticks` is an int from 0 to 2^64-1 of the protocol's own definitions."""
    value = _hello_value()
    declarations = value["body"]["declarations"]
    declarations["lookahead"] = 1.0
    with pytest.raises(ValidationError) as caught:
        _protocol(value)
    assert caught.value.pointer == "/body/declarations/lookahead"


# Generated bindings --------------------------------------------------------------


def _hello() -> protocol.MessageHello:
    return protocol.MessageHello(
        id=1,
        instance="a",
        body=protocol.HelloBody(
            declarations=protocol.Declarations(
                ports=(
                    protocol.PortDeclaration(
                        direction="in",
                        name="x",
                        schema=protocol.SchemaReference(id="s", version="1.0"),
                    ),
                ),
                retry="none",
            ),
            features=frozenset({"wake_on", "measured"}),
            implementation=protocol.Implementation(name="py", version="1"),
            instance="a",
            limits=protocol.HostLimits(
                chunk_size=65536, evidence_window=4, frame_limit=1 << 20
            ),
            versions={"1": protocol.VersionRange(minor_max=0, minor_min=0)},
        ),
    )


def test_the_dynamic_instances_schema_is_normative_and_its_bindings_current(
    tmp_path: Path,
) -> None:
    """`awere.dynamic-instances 1.0` (S3 3.8) is an AWERE schema document in spec/schema."""
    from awere.base.generated import dynamic_instances_1

    path = _SCHEMA_DIRECTORY / "dynamic-instances-1.0.json"
    schema = schema_from_value(_document("dynamic-instances-1.0.json"))
    assert (schema.id, str(schema.version)) == ("awere.dynamic-instances", "1.0")
    assert dynamic_instances_1.SCHEMA_DIGEST == schema.digest
    assert generate_bindings(schema, path.name) == Path(
        dynamic_instances_1.__file__
    ).read_text(encoding="utf-8")
    # The SDK's module of schema classes exports exactly this document.
    from awere_sdk.dynamic_instances import DynamicInstance

    handle = root_of(DynamicInstance)
    assert handle is not None
    assert handle.document() == _document("dynamic-instances-1.0.json")
    request = {"kind": "add", "group": "agents", "name": "a", "config": {"x": 1}}
    assert validate(schema, request) == request
    assert validate(schema, {**request, "reference": "r1"}) == {
        **request,
        "reference": "r1",
    }
    assert validate(schema, {"kind": "remove", "instance": "agents-1"}) == {
        "kind": "remove",
        "instance": "agents-1",
    }
    replies: list[dict[str, JsonValue]] = [
        {"kind": "added", "instance": "agents-1", "name": ""},
        {"kind": "removed", "instance": "agents-1"},
        {"kind": "refused", "request": "add", "reason": "max_instances"},
        {"kind": "added", "instance": "agents-1", "name": "", "reference": "r"},
        {"kind": "removed", "instance": "agents-1", "reference": "r"},
        {
            "kind": "refused",
            "request": "add",
            "reason": "max_instances",
            "reference": "r",
        },
    ]
    for reply in replies:
        assert validate(schema, reply) == reply


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ({"kind": "born"}, "/kind"),
        ({"group": "agents"}, "/kind"),
        ({"kind": "add"}, "/group"),
        ({"kind": "add", "group": "a", "instance": "m"}, "/instance"),
        ({"kind": "remove"}, "/instance"),
        ({"kind": "remove", "instance": "m", "group": "a"}, "/group"),
        ({"kind": "refused", "request": "add"}, "/reason"),
        ({"kind": "removed", "instance": "m", "reason": "x"}, "/reason"),
        ({"kind": "add", "group": "a", "reference": 1}, "/reference"),
        ({"kind": "removed", "instance": "m", "reference": None}, "/reference"),
    ],
)
def test_the_dynamic_instances_union_refuses_wrong_combinations(
    value: dict[str, JsonValue], path: str
) -> None:
    """The union refuses what a single struct could not."""
    schema = schema_from_value(_document("dynamic-instances-1.0.json"))
    with pytest.raises(ValidationError) as caught:
        validate(schema, value)
    assert caught.value.pointer == path


def test_generated_bindings_are_current(tmp_path: Path) -> None:
    schema = schema_from_value(_document("host-protocol-1.0.json"))
    checked_in = Path(protocol.__file__).read_text(encoding="utf-8")
    assert generate_bindings(schema, "host-protocol-1.0.json") == checked_in
    assert protocol.SCHEMA_DIGEST == schema.digest
    # The framework's development script regenerates exactly the checked-in modules.
    from tests.support.bindings import expected

    for path, text in expected().items():
        assert path.read_text(encoding="utf-8") == text, path


def test_hello_round_trips_through_canonical_json() -> None:
    message = _hello()
    data = message.encode()
    assert (
        data
        == json.dumps(
            parse_json_bytes(data), sort_keys=True, separators=(",", ":")
        ).encode()
    )
    assert protocol.MessageHello.decode(data) == message
    assert protocol.decode_message(data) == message
    assert b'"features":["measured","wake_on"]' in data


def test_encoding_omits_members_equal_to_their_default() -> None:
    data = _hello().encode()
    value = parse_json_bytes(data)
    assert isinstance(value, dict)
    assert "re" not in value
    declarations = value["body"]["declarations"]
    assert sorted(declarations) == ["ports", "retry"]
    assert "role" not in declarations["ports"][0]


def test_decoding_applies_defaults_and_accepts_any_valid_encoding() -> None:
    value = _hello_value()
    text = json.dumps(value, indent=2, sort_keys=False).encode()
    message = protocol.decode_message(text)
    assert isinstance(message, protocol.MessageHello)
    declarations = message.body.declarations
    assert declarations.category == "causal"
    assert declarations.lookahead == 0
    assert declarations.ports[0].role == "data"
    assert message.re is None
    assert message == _hello()


def test_welcome_round_trips_with_optional_members() -> None:
    welcome = protocol.MessageWelcome(
        id=1,
        re=1,
        instance="",
        body=protocol.WelcomeBody(
            features=frozenset(),
            limits=protocol.FrameworkLimits(
                chunk_size=65536,
                evidence_window=1,
                frame_limit=1 << 20,
                max_digests=64,
                max_requests=8,
                max_timers=32,
            ),
            version=protocol.VersionChoice(major=11, minor=0),
            heartbeat=protocol.Heartbeat(interval_ms=1000, tolerance_ms=3000),
            staging="/stage",
        ),
    )
    assert protocol.decode_message(welcome.encode()) == welcome
    assert protocol.MessageWelcome.decode(welcome.encode()) == welcome


def test_decoding_refuses_what_the_schema_refuses() -> None:
    for text in (
        b'{"id":1,"instance":"","kind":"welcome","body":{}}',
        b'{"id":1,"instance":"","kind":"nope","body":{}}',
        b'{"id":1,"id":2,"instance":"","kind":"hello","body":{}}',
        b"[]",
        b"",
    ):
        with pytest.raises(ValueError):
            protocol.decode_message(text)


def test_decoding_into_the_wrong_class_is_refused() -> None:
    with pytest.raises(ValueError):
        protocol.MessageWelcome.decode(_hello().encode())


def test_encoding_validates_the_instance() -> None:
    bad = protocol.Implementation(name="py", version=1)  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValidationError):
        bad.encode()


# A generated module with every type -------------------------------------------------


_KITCHEN = _doc(
    {
        "Color": {"type": "enum", "values": ["blue", "red"]},
        "Digest": {"type": "string", "pattern": "sha256:[0-9a-f]{64}"},
        "Everything": _struct(
            color={"type": "Color", "optional": True, "default": "red"},
            colors={
                "type": "set",
                "of": {"type": "Color"},
                "optional": True,
                "default": [],
            },
            digest={"type": "Digest"},
            file={"type": "object", "media_types": ["text/plain"], "optional": True},
            flag={"type": "bool", "optional": True, "default": True},
            **{"from": {"type": "string", "optional": True, "default": ""}},
            items={
                "type": "list",
                "of": {"type": "Node"},
                "optional": True,
                "default": [],
            },
            note={"type": "any", "optional": True, "default": {"a": [1, 1.0]}},
            numbers={
                "type": "set",
                "of": {"type": "int"},
                "optional": True,
                "default": [],
            },
            ratio={"type": "float"},
            table={
                "type": "map",
                "of": {"type": "list", "of": {"type": "int"}},
                "optional": True,
                "default": {},
            },
            at={"type": "int", "min": 0, "max": 2**64 - 1},
        ),
        "Node": _struct(next={"type": "Node", "optional": True}, value={"type": "int"}),
    },
    root="Everything",
)


def _import(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("kitchen_bindings", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


def test_generated_module_round_trips_every_type(tmp_path: Path) -> None:
    # "from" is a Python keyword: the attribute is spelled "from_", the member is not.
    path = tmp_path / "kitchen.py"
    path.write_text(
        generate_bindings(schema_from_value(_KITCHEN), "kitchen.json"), encoding="utf-8"
    )
    module = _import(path)
    digest = "sha256:" + "ab" * 32
    node = module.Node(value=1, next=module.Node(value=2))
    value = module.Everything(
        digest=digest,
        ratio=1.0,
        at=7,
        colors=frozenset({"red", "blue"}),
        numbers=frozenset({10, 2}),
        table={"k": (1, 2)},
        items=(node,),
        file=ObjectReference(digest=digest, size=3, media_type="text/plain"),
        from_="x",
        note={"b": None},
    )
    data = value.encode()
    parsed = parse_json_bytes(data)
    assert isinstance(parsed, dict)
    assert parsed["colors"] == ["blue", "red"] and parsed["numbers"] == [2, 10]
    assert parsed["from"] == "x" and parsed["ratio"] == 1.0
    assert isinstance(parsed["ratio"], float)
    assert module.Everything.decode(data) == value
    minimal = module.Everything(digest=digest, ratio=0.5, at=0)
    assert minimal.encode() == (
        b'{"at":0,"digest":"' + digest.encode() + b'","ratio":0.5}'
    )
    again = module.Everything.decode(minimal.encode())
    assert again == minimal and again.note == {"a": [1, 1.0]}
    assert (
        module.Everything.decode(
            b'{"at":0,"digest":"%s","ratio":0.5}' % digest.encode()
        )
        == minimal
    )


def test_a_set_of_objects_is_refused_by_the_document_check() -> None:
    """References have no order, so a set of them could never validate."""
    document = _doc(
        {
            "T": _struct(
                many={
                    "type": "set",
                    "of": {"type": "object", "media_types": ["text/plain"]},
                }
            )
        },
        root="T",
    )
    with pytest.raises(SchemaDocumentError, match="set elements are"):
        schema_from_value(document)


_PICTURES = _doc(
    {
        "Pictures": _struct(
            cover={"type": "object", "media_types": ["image/png"], "optional": True},
            gallery={
                "type": "list",
                "of": {"type": "object", "media_types": ["image/png"]},
                "optional": True,
                "default": [],
            },
            named={
                "type": "map",
                "of": {"type": "object", "media_types": ["image/png"]},
                "optional": True,
                "default": {},
            },
            note={"type": "string", "optional": True, "default": ""},
        )
    },
    root="Pictures",
)


def test_bindings_carry_sdk_objects_both_ways(tmp_path: Path) -> None:
    """An `sdk.Object` at an object position goes through `to_value` unchanged and
    comes back out of `from_value` as itself; `encode` and `decode` stay references."""
    path = tmp_path / "pictures.py"
    path.write_text(
        generate_bindings(schema_from_value(_PICTURES), "pictures.json"),
        encoding="utf-8",
    )
    module = _import(path)
    schema = schema_from_value(_PICTURES)
    one, two = sdk.Object(b"one", "image/png"), sdk.Object(b"two!", "image/png")
    value = module.Pictures(cover=one, gallery=(one, two), named={"a/b": two})
    sent = module.BINDING.to_value(value)
    assert sent["cover"] is one and sent["gallery"] == [one, two]
    assert sent["named"] == {"a/b": two}
    # The SDK lists exactly these objects, with their pointers (S5 5.7.2).
    from awere_sdk._values import split_objects

    plain, listed = split_objects(sent, "the value")
    assert [at for at, _ in listed] == [
        "/cover",
        "/gallery/0",
        "/gallery/1",
        "/named/a~1b",
    ]
    assert find_objects(schema, plain, "Pictures") == [
        (at, {"digest": o.digest, "media_type": "image/png", "size": len(o.data)})
        for at, o in listed
    ]
    received = module.BINDING.from_value("Pictures", sent)
    assert received == value
    assert received.cover is one and received.gallery[1] is two
    assert received.named["a/b"] is two
    # Canonical JSON holds references only, and decodes to references.
    data = value.encode()
    parsed = parse_json_bytes(data)
    assert isinstance(parsed, dict) and parsed["cover"]["digest"] == one.digest
    decoded = module.Pictures.decode(data)
    assert decoded.cover == ObjectReference(one.digest, 3, "image/png")
    # A reference-shaped value that no object backs stays a reference.
    assert module.BINDING.from_value("Pictures", plain).cover == decoded.cover


def test_bindings_check_an_object_against_the_schema(tmp_path: Path) -> None:
    path = tmp_path / "pictures.py"
    path.write_text(
        generate_bindings(schema_from_value(_PICTURES), "pictures.json"),
        encoding="utf-8",
    )
    module = _import(path)
    wrong = module.Pictures(cover=sdk.Object(b"x", "text/plain"))
    with pytest.raises(ValidationError, match="media_type"):
        module.BINDING.to_value(wrong)
    with pytest.raises(ValidationError, match="media_type"):
        module.BINDING.from_value("Pictures", {"cover": sdk.Object(b"x", "text/plain")})
    with pytest.raises(TypeError, match="ObjectReference or an ObjectLike"):
        module.BINDING.to_value(module.Pictures(cover=b"bytes"))


def test_generator_refuses_member_names_that_clash_with_the_bindings() -> None:
    document = _doc({"T": _struct(encode={"type": "int"})}, root="T")
    with pytest.raises(ValueError):
        generate_bindings(schema_from_value(document), "x.json")


def test_the_evolution_check_tells_one_from_one_point_zero_in_a_default() -> None:
    from awere.base.schema import Schema
    from awere.base.schema.compat import minor_evolution_problem

    def document(version: str, default: object) -> Schema:
        field = {"type": "any", "optional": True, "default": default}
        body = {
            "format": "awere.schema",
            "format_version": 1,
            "id": "evolving",
            "version": version,
            "root": {"type": "any"},
            "types": {"T": {"type": "struct", "fields": {"k": field}}},
        }
        return schema_from_value(cast(JsonValue, body))

    older = document("1.0", {"k": 1})
    assert minor_evolution_problem(older, document("1.1", {"k": 1})) is None
    problem = minor_evolution_problem(older, document("1.1", {"k": 1.0}))
    assert problem is not None and "the default changes" in problem
