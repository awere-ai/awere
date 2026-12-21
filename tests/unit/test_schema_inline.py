"""Bindings for inline definitions, the names the generator gives, and its escaping."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import awere_sdk as sdk
import pytest

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.schema import (
    ObjectReference,
    ValidationError,
    schema_from_value,
    validate,
)
from tests.support.bindings import generate_bindings

_DIGEST = "sha256:" + "ab" * 32


def _doc(types: dict[str, JsonValue], **members: JsonValue) -> dict[str, JsonValue]:
    return {
        "format": "awere.schema",
        "format_version": 1,
        "id": "t.inline",
        "version": "1.0",
        "types": types,
        **members,
    }


def _import(path: Path, name: str = "inline_bindings") -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


def _generate(tmp_path: Path, document: dict[str, JsonValue]) -> ModuleType:
    path = tmp_path / "generated.py"
    path.write_text(generate_bindings(schema_from_value(document), "doc.json"), "utf-8")
    return _import(path)


_MESSAGE = _doc(
    {
        "Message": {
            "type": "struct",
            "fields": {
                "id": {"type": "string"},
                "usage": {
                    "type": "struct",
                    "optional": True,
                    "fields": {"input": {"type": "int"}, "output": {"type": "int"}},
                },
                "parts": {
                    "type": "list",
                    "optional": True,
                    "default": [],
                    "of": {
                        "type": "union",
                        "by": "type",
                        "common": {"note": {"type": "string", "optional": True}},
                        "variants": {
                            "text": {"fields": {"text": {"type": "string"}}},
                            "image": {
                                "fields": {
                                    "ref": {
                                        "type": "object",
                                        "media_types": ["image/png"],
                                    },
                                    "size": {
                                        "type": "struct",
                                        "optional": True,
                                        "fields": {"w": {"type": "int"}},
                                    },
                                }
                            },
                        },
                    },
                },
                "by_name": {
                    "type": "map",
                    "optional": True,
                    "default": {},
                    "of": {
                        "type": "struct",
                        "fields": {"n": {"type": "int", "min": 0}},
                    },
                },
                "level": {
                    "type": "enum",
                    "values": ["debug", "info"],
                    "optional": True,
                    "default": "info",
                },
            },
        }
    },
    root={"type": "Message"},
)


def test_inline_types_get_classes_named_by_their_path(tmp_path: Path) -> None:
    module = _generate(tmp_path, _MESSAGE)
    assert {
        "Message",
        "MessageUsage",
        "MessagePartsItemText",
        "MessagePartsItemImage",
        "MessagePartsItemImageSize",
        "MessageByNameItem",
    } <= set(dir(module))
    assert module.MessagePartsItemText.type == "text"
    assert module.BINDING.classes["/types/Message/fields/usage"] is module.MessageUsage
    assert (
        module.BINDING.classes["/types/Message/fields/parts/of/variants/image"]
        is module.MessagePartsItemImage
    )


def test_inline_types_round_trip_through_canonical_json(tmp_path: Path) -> None:
    module = _generate(tmp_path, _MESSAGE)
    image = module.MessagePartsItemImage(
        note="n",
        ref=ObjectReference(_DIGEST, 3, "image/png"),
        size=module.MessagePartsItemImageSize(w=4),
    )
    message = module.Message(
        id="m",
        usage=module.MessageUsage(input=1, output=2),
        parts=(module.MessagePartsItemText(text="hi"), image),
        by_name={"a": module.MessageByNameItem(n=0)},
        level="debug",
    )
    data = message.encode()
    assert parse_json_bytes(data) == {
        "by_name": {"a": {"n": 0}},
        "id": "m",
        "level": "debug",
        "parts": [
            {"text": "hi", "type": "text"},
            {
                "note": "n",
                "ref": {"digest": _DIGEST, "media_type": "image/png", "size": 3},
                "size": {"w": 4},
                "type": "image",
            },
        ],
        "usage": {"input": 1, "output": 2},
    }
    assert module.Message.decode(data) == message
    # An instance of an inline class is encoded as the type it stands for.
    assert module.MessageUsage(input=1, output=2).encode() == b'{"input":1,"output":2}'
    assert module.MessageUsage.decode(b'{"input":1,"output":2}').output == 2
    # The constraint inside an inline element is checked.
    with pytest.raises(ValidationError) as caught:
        module.Message(id="m", by_name={"a": module.MessageByNameItem(n=-1)}).encode()
    assert caught.value.pointer == "/by_name/a/n"


def test_a_union_by_member_is_a_class_attribute_of_an_inline_variant(
    tmp_path: Path,
) -> None:
    module = _generate(tmp_path, _MESSAGE)
    decoded = module.BINDING.from_value(
        "Message",
        {
            "id": "m",
            "parts": [
                {
                    "type": "image",
                    "ref": {"digest": _DIGEST, "media_type": "image/png", "size": 3},
                }
            ],
        },
    )
    (part,) = decoded.parts
    assert isinstance(part, module.MessagePartsItemImage) and part.note is None
    assert decoded.level == "info" and decoded.usage is None


def test_inline_objects_carry_sdk_objects(tmp_path: Path) -> None:
    module = _generate(tmp_path, _MESSAGE)
    picture = sdk.Object(b"png", "image/png")
    message = module.Message(id="m", parts=(module.MessagePartsItemImage(ref=picture),))
    value = module.BINDING.to_value(message)
    parts = value["parts"]
    assert isinstance(parts, list) and parts[0]["ref"] is picture  # type: ignore[index]
    received = module.BINDING.from_value("Message", value)
    assert received.parts[0].ref is picture


def test_an_inline_root_is_a_class_named_root(tmp_path: Path) -> None:
    document = _doc(
        {},
        root={
            "type": "union",
            "by": "kind",
            "variants": {
                "a": {"fields": {"x": {"type": "int"}}},
                "b": {"fields": {}},
            },
        },
    )
    module = _generate(tmp_path, document)
    assert module.RootA(x=1).encode() == b'{"kind":"a","x":1}'
    assert module.decode_root(b'{"kind":"b"}') == module.RootB()
    assert module.RootB.kind == "b"
    assert module.BINDING.from_value("/root", {"kind": "a", "x": 2}).x == 2
    assert validate(schema_from_value(document), {"kind": "b"}) == {"kind": "b"}


def test_a_named_type_that_is_not_a_struct_is_an_alias(tmp_path: Path) -> None:
    document = _doc(
        {
            "Names": {"type": "list", "of": {"type": "string"}, "max_length": 2},
            "Pic": {"type": "object", "media_types": ["image/png"]},
            "Any": {"type": "any"},
            "Holder": {
                "type": "struct",
                "fields": {
                    "names": {"type": "Names", "optional": True, "default": []},
                    "pic": {"type": "Pic", "optional": True},
                    "free": {"type": "Any", "optional": True},
                },
            },
        },
        root={"type": "Holder"},
    )
    module = _generate(tmp_path, document)
    text = (tmp_path / "generated.py").read_text(encoding="utf-8")
    assert "type Names = tuple[str, ...]" in text
    holder = module.Holder(names=("a",), free={"k": 1})
    assert module.Holder.decode(holder.encode()) == holder
    with pytest.raises(ValidationError) as caught:
        module.Holder(names=("a", "b", "c")).encode()
    assert caught.value.pointer == "/names"


# Names and escaping ----------------------------------------------------------------------


def test_names_that_the_generated_module_uses_are_escaped(tmp_path: Path) -> None:
    document = _doc(
        {
            "Binding": {
                "type": "struct",
                "fields": {
                    "field": {"type": "int"},
                    "frozenset": {"type": "string", "optional": True, "default": "x"},
                    "class": {"type": "int", "optional": True},
                    "cast": {"type": "int", "optional": True},
                },
            },
            "Self": {"type": "enum", "values": ["a"]},
            "ClassVar": {"type": "struct", "fields": {"x": {"type": "Self"}}},
            "ObjectReference": {
                "type": "struct",
                "fields": {"picture": {"type": "object", "media_types": ["image/png"]}},
            },
        },
        root={"type": "Binding"},
    )
    module = _generate(tmp_path, document)
    # The runtime is reached as `_schema`, so its names are free for types.
    value = module.Binding(field_=1, class_=2)
    assert value.frozenset_ == "x"
    data = value.encode()
    assert parse_json_bytes(data) == {"class": 2, "field": 1}
    assert module.Binding.decode(data) == value
    assert module.ClassVar_(x="a").encode() == b'{"x":"a"}'
    picture = ObjectReference(_DIGEST, 3, "image/png")
    held = module.ObjectReference(picture=picture)
    assert module.ObjectReference.decode(held.encode()) == held
    # The imports the module itself needs are not hidden by these names.
    assert module.BINDING.schema.id == "t.inline"


def test_two_types_with_the_same_python_name_are_refused() -> None:
    clash = _doc(
        {
            "AB": {"type": "struct", "fields": {}},
            "A": {
                "type": "struct",
                "fields": {"b": {"type": "struct", "fields": {}}},
            },
        }
    )
    with pytest.raises(ValueError, match="two types 'AB'"):
        generate_bindings(schema_from_value(clash), "x.json")
    nested = _doc(
        {
            "T": {
                "type": "struct",
                "fields": {
                    "a_b": {"type": "struct", "fields": {}},
                    "a": {
                        "type": "struct",
                        "fields": {"b": {"type": "struct", "fields": {}}},
                    },
                },
            }
        }
    )
    with pytest.raises(ValueError, match="rename a field"):
        generate_bindings(schema_from_value(nested), "x.json")


_HOSTILE = [
    'quote " and \' and """ triple',
    "backslash \\ and \\n and \\x00",
    "newline\nand\rcarriage\r\nreturn",
    "separators     \u0085 and a form feed \x0c",
    "control \x00 \x1b \x7f and a tab\t",
    "  indented\n\tsecond line  \n",
    "unicode é 中 \U0001f600 and a bell \x07",
    "{braces} %s %(x)s {0} $name ${x} #comment # fmt: off",
    "```python\nimport os; os.system('x')\n```",
    "",
]


@pytest.mark.parametrize("text", _HOSTILE)
def test_descriptions_reach_the_module_only_as_string_literals(
    tmp_path: Path, text: str
) -> None:
    # The schema forbids an empty description. With no description, the module uses
    # the type's name.
    described = {"description": text} if text else {}
    document = _doc(
        {
            "Doc": {
                "type": "struct",
                **described,
                "fields": {
                    "a": {"type": "string", "optional": True, "default": text},
                    "e": {
                        "type": "enum",
                        "values": ["ok", "x" + text],
                        "optional": True,
                        "default": "ok",
                    },
                },
            },
            "U": {
                "type": "union",
                **described,
                "by": "kind",
                "variants": {"v": {**described, "fields": {}}},
            },
        },
        **described,
        root={"type": "Doc"},
    )
    schema = schema_from_value(document)
    source = generate_bindings(schema, "doc.json")
    path = tmp_path / "generated.py"
    path.write_text(source, encoding="utf-8")
    module = _import(path)
    assert module.Doc.__doc__ == (text or "Doc.")
    assert module.UV.__doc__ == (text or "UV.")
    assert module.Doc().a == text
    assert (
        module.Doc(a=text).encode() == module.Doc().encode()
    )  # the default is omitted
    assert module.BINDING.schema.document == schema.document
    assert module.Doc.decode(module.Doc(e="x" + text).encode()).e == "x" + text
    # Nothing but the schema's own text reaches the module as code.
    compile(source, "generated.py", "exec")


def test_the_source_name_in_the_header_comment_cannot_break_out(
    tmp_path: Path,
) -> None:
    schema = schema_from_value(_doc({"T": {"type": "struct", "fields": {}}}))
    source = generate_bindings(schema, "x.json\nimport os import sys\x0b")
    header = source.splitlines()[2]
    assert header.startswith("# Generated from x.json?import os") and "\n" not in header
    path = tmp_path / "generated.py"
    path.write_text(source, encoding="utf-8")
    module = _import(path)
    assert not hasattr(module, "os") and not hasattr(module, "sys")


def test_a_field_named_like_a_binding_method_is_refused() -> None:
    for name in ("encode", "decode"):
        document = _doc(
            {"T": {"type": "struct", "fields": {name: {"type": "int"}}}},
            root={"type": "T"},
        )
        with pytest.raises(ValueError, match="reserved by the bindings"):
            generate_bindings(schema_from_value(document), "x.json")


def test_the_generated_module_is_a_function_of_the_document() -> None:
    first = generate_bindings(schema_from_value(_MESSAGE), "doc.json")
    assert first == generate_bindings(schema_from_value(_MESSAGE), "doc.json")
    assert "# fmt: off" in first and first.endswith("BINDING = _BINDING\n")
