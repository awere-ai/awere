"""The schema language awere-schema 3: union `by`, value constraints, `number`, I-Regexp.

The vectors in ``spec/vectors/schema-1.json`` (``test_schema_vectors.py``) carry the
cases of the language. These tests cover what vectors cannot: the parsed form, the
generated bindings, the command line and the I-Regexp matcher's limits.
"""

from __future__ import annotations

import importlib.util
import json
import random
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import cast

import awere_sdk as sdk
import pytest
from awere_sdk._authoring.generate import generate_module
from awere_sdk._schemas import root_of

from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.errors import ProtocolViolation
from awere.base.protocol.objects import check_port_value
from awere.base.schema import (
    Constraints,
    EnumDef,
    ListOf,
    Named,
    ObjectDef,
    Primitive,
    SchemaDocumentError,
    StructDef,
    UnionDef,
    ValidationError,
    schema_from_value,
    validate,
)
from awere.base.schema.iregexp import (
    MAX_EXPANDED_SIZE,
    MAX_NESTING_DEPTH,
    MAX_PATTERN_LENGTH,
    MAX_REPEAT,
    IRegexpError,
    compile_iregexp,
)
from awere.cli import main as awere_main
from tests.support.bindings import generate_bindings
from tests.support.cost import relative_cost
from tests.support.releases import write_release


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


def _import(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("constraint_bindings", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


_CHAT = _doc(
    {
        "Part": {
            "type": "union",
            "by": "type",
            "variants": {
                "image": {
                    "fields": {
                        "kind": {"type": "string"},
                        "source": {
                            "type": "object",
                            "media_types": ["image/png"],
                            "optional": True,
                        },
                    }
                },
                "text": {"fields": {"text": {"type": "string", "min_length": 1}}},
            },
        },
        "Msg": {
            "type": "union",
            "by": "role",
            "common": {
                "parts": {
                    "type": "list",
                    "of": {"type": "Part"},
                    "optional": True,
                    "default": [],
                    "max_length": 3,
                }
            },
            "variants": {
                "tool": {
                    "fields": {
                        "call_id": {"type": "string", "pattern": "call_[0-9]+"},
                        "score": {"type": "number", "optional": True, "max": 10},
                    }
                },
                "user": {
                    "fields": {
                        "age": {"type": "int", "optional": True, "min": 0, "max": 150}
                    }
                },
            },
        },
    },
    root="Msg",
)


# Documents ------------------------------------------------------------------------


def test_the_parsed_form_holds_by_and_constraints() -> None:
    schema = schema_from_value(_CHAT)
    msg, part = schema.types["Msg"], schema.types["Part"]
    assert isinstance(msg, UnionDef) and isinstance(part, UnionDef)
    assert (msg.by, part.by) == ("role", "type")
    parts = msg.common["parts"].type
    assert isinstance(parts, ListOf) and parts.constraints == Constraints(max_length=3)
    assert parts.of == Named("Part")
    assert msg.variants["tool"].fields["call_id"].type == Primitive(
        "string", Constraints(pattern="call_[0-9]+")
    )
    score = msg.variants["tool"].fields["score"].type
    assert isinstance(score, Primitive) and score.constraints == Constraints(max=10)
    assert type(score.constraints.max) is int  # type: ignore[union-attr]
    assert msg.variants["user"].fields["age"].type == Primitive(
        "int", Constraints(min=0, max=150)
    )
    assert part.variants["text"].fields["text"].type == Primitive(
        "string", Constraints(min_length=1)
    )
    source = part.variants["image"].fields["source"]
    assert source.type == ObjectDef(("image/png",)) and source.optional


def test_inline_definitions_are_types_where_they_stand() -> None:
    document = _doc(
        {},
        root={
            "type": "struct",
            "description": "d",
            "fields": {
                "usage": {
                    "type": "struct",
                    "optional": True,
                    "description": "u",
                    "fields": {"n": {"type": "int"}},
                },
                "level": {"type": "enum", "values": ["a", "b"]},
            },
        },
    )
    schema = schema_from_value(document)
    assert isinstance(schema.root, StructDef) and schema.root.description == "d"
    usage = schema.root.fields["usage"]
    assert isinstance(usage.type, StructDef) and usage.description == "u"
    assert usage.optional and usage.type.fields["n"].type == Primitive("int")
    assert schema.root.fields["level"].type == EnumDef(("a", "b"))
    assert validate(schema, {"level": "a", "usage": {"n": 1}}) == {
        "usage": {"n": 1},
        "level": "a",
    }


def union_document(by: str | None) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {"type": "union", "variants": {"v": {"fields": {}}}}
    if by is not None:
        result["by"] = by
    return result


def test_a_field_without_constraints_has_none() -> None:
    schema = schema_from_value(_doc({"T": _struct(a={"type": "int"})}))
    struct = schema.types["T"]
    assert isinstance(struct, StructDef)
    assert struct.fields["a"].type == Primitive("int", None)


@pytest.mark.parametrize("format_", ["awere-schema-1", "awere-schema-2"])
def test_other_schema_languages_are_refused(format_: str) -> None:
    document = {**_doc({"T": _struct(a={"type": "int"})}), "format": format_}
    with pytest.raises(SchemaDocumentError) as caught:
        schema_from_value(document)
    assert caught.value.pointer == "/format"
    assert "not an awere.schema document" in caught.value.reason


def test_union_requires_by() -> None:
    with pytest.raises(SchemaDocumentError) as caught:
        schema_from_value(_doc({"U": union_document(None)}))
    assert caught.value.pointer == "/types/U/by"


def test_by_may_not_be_a_member_name_of_the_union() -> None:

    def union(tag: str, **fields: JsonValue) -> dict[str, JsonValue]:
        return _doc(
            {
                "U": {
                    "type": "union",
                    "by": tag,
                    "common": {"id": {"type": "int"}},
                    "variants": {
                        "v": {"fields": {"type": {"type": "string"}, **fields}}
                    },
                }
            }
        )

    with pytest.raises(SchemaDocumentError) as caught:
        schema_from_value(union("type"))
    assert caught.value.pointer == "/types/U/variants/v/fields/type"
    # with another tag the same field is fine, and so is a field named kind
    assert schema_from_value(union("other", kind={"type": "int"}))


def test_default_values_must_meet_the_constraints_of_their_field() -> None:
    field = {"type": "int", "optional": True, "default": 1, "min": 2}
    with pytest.raises(SchemaDocumentError) as caught:
        schema_from_value(_doc({"T": _struct(a=field)}))
    assert caught.value.pointer == "/types/T/fields/a/default"


# Validation -----------------------------------------------------------------------


def test_bounds_compare_across_int_and_float_exactly() -> None:
    schema = schema_from_value(
        _doc({"T": _struct(n={"type": "number", "min": 1, "max": 1.5})}, root="T")
    )
    for good in (1, 1.0, 1.25, 1.5):
        assert validate(schema, {"n": good}) == {"n": good}
    for bad in (0, 0.999999, 1.5000000000000002, 2):
        with pytest.raises(ValidationError) as caught:
            validate(schema, {"n": bad})
        assert caught.value.pointer == "/n"
    # 2**53 + 1 is not a float: an int and a float that look alike are compared exactly
    big = schema_from_value(
        _doc({"T": _struct(n={"type": "number", "max": 9007199254740992.0})}, root="T")
    )
    validate(big, {"n": 9007199254740992})
    with pytest.raises(ValidationError):
        validate(big, {"n": 9007199254740993})


def test_a_number_keeps_the_type_of_its_literal() -> None:
    schema = schema_from_value(_doc({"T": _struct(n={"type": "number"})}, root="T"))
    one = cast(dict[str, JsonValue], validate(schema, {"n": 1}))["n"]
    one_float = cast(dict[str, JsonValue], validate(schema, {"n": 1.0}))["n"]
    assert type(one) is int and type(one_float) is float


def test_the_error_reason_names_the_violated_constraint() -> None:
    schema = schema_from_value(_CHAT)
    cases: list[tuple[dict[str, JsonValue], str, str]] = [
        ({"role": "user", "age": 151}, "/age", "maximum"),
        ({"role": "user", "age": -1}, "/age", "minimum"),
        ({"role": "tool", "call_id": "x"}, "/call_id", "pattern"),
        ({"role": "tool", "call_id": "call_1", "score": 11}, "/score", "maximum"),
        (
            {"role": "user", "parts": [{"type": "text", "text": ""}]},
            "/parts/0/text",
            "minimum",
        ),
        (
            {"role": "user", "parts": [{"type": "image", "kind": "k"}] * 4},
            "/parts",
            "maximum",
        ),
    ]
    for value, path, word in cases:
        with pytest.raises(ValidationError) as caught:
            validate(schema, value)
        assert caught.value.pointer == path and word in caught.value.reason, value


def test_union_values_may_carry_a_member_named_kind() -> None:
    schema = schema_from_value(_CHAT)
    value = {"role": "user", "parts": [{"type": "image", "kind": "photo"}]}
    assert validate(schema, value) == value
    with pytest.raises(ValidationError) as caught:
        validate(schema, {"kind": "user"})
    assert caught.value.pointer == "/role"


def test_a_constraint_violation_in_an_output_is_a_protocol_violation() -> None:
    """The framework checks outputs before it commits them (S5 5.14)."""
    schema = schema_from_value(_CHAT)
    good = wire.Output(port="out", value={"role": "user", "age": 3}, object_pointers=())
    check_port_value(schema, "Msg", good)
    bad = wire.Output(
        port="out", value={"role": "user", "age": 300}, object_pointers=()
    )
    with pytest.raises(ProtocolViolation, match="output_schema_invalid") as caught:
        check_port_value(schema, "Msg", bad)
    assert "/age" in str(caught.value)


# Generated bindings ----------------------------------------------------------------


@pytest.fixture
def chat(tmp_path: Path) -> ModuleType:
    path = tmp_path / "chat.py"
    path.write_text(
        generate_bindings(schema_from_value(_CHAT), "chat.json"), encoding="utf-8"
    )
    return _import(path)


def test_generated_classes_expose_the_by_member(chat: ModuleType) -> None:
    assert chat.MsgUser.role == "user" and chat.MsgTool.role == "tool"
    assert chat.PartText.type == "text" and chat.PartImage.type == "image"
    assert not hasattr(chat.MsgUser, "kind")
    image = chat.PartImage(kind="photo")  # a variant field named like the default tag
    assert image.kind == "photo" and image.type == "image"
    assert chat.MsgUser(parts=(image,)).encode() == (
        b'{"parts":[{"kind":"photo","type":"image"}],"role":"user"}'
    )


def test_a_union_by_kind_has_a_kind_attribute(tmp_path: Path) -> None:
    document = _doc({"U": union_document("kind")}, root="U")
    path = tmp_path / "u.py"
    path.write_text(generate_bindings(schema_from_value(document), "u.json"), "utf-8")
    module = _import(path)
    assert module.UV.kind == "v"


def test_bindings_round_trip_and_decode_by_the_by_member(chat: ModuleType) -> None:
    message = chat.MsgTool(
        call_id="call_7",
        score=2.5,
        parts=(chat.PartText(text="hi"), chat.PartImage(kind="k")),
    )
    data = message.encode()
    assert json.loads(data)["role"] == "tool"
    assert chat.decode_msg(data) == message
    assert chat.MsgTool.decode(data) == message
    with pytest.raises(ValueError):
        chat.MsgUser.decode(data)
    user = chat.BINDING.from_value("Msg", {"role": "user", "age": 3})
    assert user == chat.MsgUser(age=3)
    score = chat.decode_msg(
        canonical_bytes({"role": "tool", "call_id": "call_1", "score": 3})
    )
    assert type(score.score) is int


def test_constraints_are_checked_by_build_encode_and_from_value(
    chat: ModuleType,
) -> None:
    schema = chat.BINDING.schema
    bad = {"role": "user", "age": 200}
    with pytest.raises(ValidationError):
        chat.BINDING.from_value("Msg", bad)
    with pytest.raises(ValidationError):
        chat.decode_msg(canonical_bytes(bad))
    # building from what `validate` returned: the result of an invalid value never exists
    with pytest.raises(ValidationError):
        chat.BINDING.build("Msg", validate(schema, bad))
    assert chat.BINDING.build("Msg", validate(schema, {"role": "user", "age": 5}))
    # an instance built by hand is checked when it is encoded
    invalid = chat.MsgUser(age=-1)
    with pytest.raises(ValidationError):
        invalid.encode()
    with pytest.raises(ValidationError):
        chat.BINDING.to_value(chat.MsgTool(call_id="bad"))
    with pytest.raises(ValidationError):
        chat.MsgUser(parts=(chat.PartText(text=""),)).encode()
    with pytest.raises(ValidationError):
        chat.BINDING.from_value(
            "Msg", {"role": "user", "parts": [{"type": "text", "text": "a"}] * 4}
        )


def test_bindings_pass_objects_through_a_tagged_union(chat: ModuleType) -> None:
    image = chat.PartImage(kind="k", source=sdk.Object(b"png", "image/png"))
    value = chat.BINDING.to_value(chat.MsgUser(parts=(image,)))
    assert value["role"] == "user"
    parts = cast(list[dict[str, JsonValue]], value["parts"])
    assert parts[0]["type"] == "image" and isinstance(parts[0]["source"], sdk.Object)


def test_a_reserved_by_name_cannot_reach_the_generator() -> None:
    with pytest.raises(SchemaDocumentError):
        schema_from_value(_doc({"U": union_document("decode")}))


# Command line -----------------------------------------------------------------------


def test_the_command_line_checks_validates_and_generates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    schema = tmp_path / "chat-1.json"
    schema.write_bytes(canonical_bytes(_CHAT))
    assert awere_main(["schema", "check", str(schema)]) == 0
    good = tmp_path / "good.json"
    good.write_bytes(canonical_bytes({"role": "user", "age": 40}))
    schema_id = _CHAT["id"]
    assert isinstance(schema_id, str)
    source = write_release(tmp_path / "release", schema_id.rpartition(".")[0], [_CHAT])
    package = [str(source), schema_id, str(_CHAT["version"])]
    assert awere_main(["schema", "validate", *package, str(good)]) == 0
    bad = tmp_path / "bad.json"
    bad.write_bytes(canonical_bytes({"role": "user", "age": 400}))
    capsys.readouterr()
    assert awere_main(["schema", "validate", *package, str(bad)]) != 0
    shown = capsys.readouterr()
    assert "/age" in shown.out + shown.err
    # The SDK generates schema classes from the document (`awere-sdk schema sync`),
    # deterministically, and the classes export the document again.
    text = generate_module([_CHAT])
    assert text == generate_module([_CHAT])
    out = tmp_path / "chat_1.py"
    out.write_text(text, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("chat_generated", out)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # the classes' annotations resolve through it
    try:
        spec.loader.exec_module(module)
        assert _document_of(module.SCHEMA) == _CHAT
    finally:
        del sys.modules[spec.name]
    broken = tmp_path / "broken.json"
    broken.write_bytes(
        canonical_bytes(_doc({"T": _struct(a={"type": "string", "pattern": "\\d"})}))
    )
    assert awere_main(["schema", "check", str(broken)]) == 1
    assert "I-Regexp" in capsys.readouterr().out


# I-Regexp --------------------------------------------------------------------------


def test_matching_takes_linear_time_where_backtracking_engines_explode() -> None:
    pattern = compile_iregexp(
        "(a|aa)+$"
    )  # `$` is a literal: this never matches "aaa..."
    text = "a" * 5000 + "b"
    started = time.thread_time()  # CPU time: other processes' load does not count
    assert not pattern.fullmatch(text)
    assert not compile_iregexp("(a*)*b").fullmatch("a" * 5000)
    assert compile_iregexp("(a|aa)+b").fullmatch("a" * 5000 + "b")
    assert time.thread_time() - started < 5


def test_a_pattern_keeps_little_between_matches() -> None:
    """The caches that make matching fast do not outlive a match that filled them, so
    the memory of many cached patterns is small; the result is the same."""
    from awere.base.schema.iregexp import _KEPT

    pattern = compile_iregexp("(.*a){12}")
    text = "".join(chr(0x4E00 + n % 5000) + "a" * (n % 3) for n in range(30_000))
    assert pattern.fullmatch(text) == pattern.fullmatch(text)
    assert pattern.fullmatch(text + "a" * 12)
    for cache in (pattern._steps, pattern._chars, pattern._classes):
        assert len(cache) <= _KEPT
    assert pattern._cached_steps <= _KEPT
    assert compile_iregexp.cache_info().maxsize == 128


def test_the_limits_are_those_of_the_readme() -> None:
    readme = (Path(__file__).parents[2] / "spec" / "schema" / "README.md").read_text()
    for limit in (
        MAX_PATTERN_LENGTH,
        MAX_NESTING_DEPTH,
        MAX_REPEAT,
        MAX_EXPANDED_SIZE,
    ):
        assert (
            f"{limit:,}" in readme or f"| {limit} " in readme or f"{limit} (" in readme
        )


@pytest.mark.parametrize(
    ("pattern", "accepted"),
    [
        (f"a{{{MAX_EXPANDED_SIZE}}}", True),
        (f"a{{{MAX_EXPANDED_SIZE + 1}}}", False),
        (f"a{{{MAX_EXPANDED_SIZE - 1}}}b", True),
        (f"a{{{MAX_EXPANDED_SIZE - 1}}}bc", False),
        ("(a|b){128}", True),  # a choice counts the sum of its options
        ("(a|b){129}", False),
        ("(|){128}", True),  # an empty branch counts 1
        ("(|){129}", False),
        ("((){16}){16}", True),  # an empty group counts 1
        ("((){16}){17}", False),
        ("(a{0}){256}", True),  # a zero count still counts the item once
        ("(a{0}){257}", False),
        ("a{255,}", True),  # an open end counts n + 1
        ("a{256,}", False),
        ("(a+){128}", True),  # + counts 2
        ("(a+){129}", False),
        ("(a*){256}", True),  # * and ? count 1
        ("(a?){257}", False),
        ("(((){256}){256}){256}", False),
        ("(((){20000}){20000}){20000}", False),
        ("((a{200}){200}){200}", False),
        ("a{99999999}", False),
    ],
)
def test_the_expanded_size_of_a_pattern_is_limited(
    pattern: str, accepted: bool
) -> None:
    started = time.thread_time()
    if accepted:
        assert compile_iregexp(pattern)
    else:
        with pytest.raises(IRegexpError, match="too large|over the limit"):
            compile_iregexp(pattern)
    assert time.thread_time() - started < 1  # refused before anything is built


def test_the_nesting_depth_is_limited_without_a_recursion_error() -> None:
    depth = MAX_NESTING_DEPTH
    assert compile_iregexp("(" * depth + "a" + ")" * depth).fullmatch("a")
    for count in (depth + 1, 300, 2000):
        with pytest.raises(IRegexpError, match="nest deeper"):
            compile_iregexp("(" * count + "a" + ")" * count)
    with pytest.raises(IRegexpError, match="nest deeper"):
        compile_iregexp("(" * 400 + "a" + ")*" * 400)
    # Groups side by side do not nest.
    assert compile_iregexp("(a)" * 100).fullmatch("a" * 100)


def test_the_pattern_length_is_limited() -> None:
    long_class = "[" + "a" * (MAX_PATTERN_LENGTH - 2) + "]"  # one item: size 1
    assert len(long_class) == MAX_PATTERN_LENGTH and compile_iregexp(long_class)
    with pytest.raises(IRegexpError, match="too long"):
        compile_iregexp(long_class + "a")


def test_a_pattern_over_a_limit_is_a_document_error_not_a_crash() -> None:
    for pattern in ("(" * 300 + "a" + ")" * 300, "(((){256}){256}){256}"):
        document = _doc({"T": _struct(a={"type": "string", "pattern": pattern})})
        with pytest.raises(SchemaDocumentError) as caught:
            schema_from_value(document)
        assert caught.value.pointer == "/types/T/fields/a/pattern"


def test_matching_a_mebibyte_against_a_maximal_pattern_is_fast() -> None:
    random.seed(7)
    text = "".join(random.choices("ax", k=1 << 20))
    patterns = [
        f"(a|x)*a(a|x){{{MAX_EXPANDED_SIZE // 2 - 6}}}",  # many live states
        f"(a|x)*a(a|x){{0,{MAX_EXPANDED_SIZE // 2 - 6}}}",
        f"((a|x)*a(a|x){{0,{MAX_EXPANDED_SIZE // 10}}}){{1,4}}",
        f"[ax]{{{MAX_EXPANDED_SIZE}}}",
        "(a|x)*",
    ]
    for pattern in patterns:
        # In plain Python passes over a mebibyte, measured beside the match: a busy
        # machine slows both alike. The slowest pattern costs about 50 of them (0.9 s
        # on the reference machine, where the limit is about 3 s).
        cost = relative_cost(lambda: compile_iregexp(pattern).fullmatch(text))
        assert cost < 150, (pattern, cost)


def test_the_step_cache_and_the_direct_step_agree() -> None:
    from awere.base.schema import iregexp

    random.seed(11)
    for pattern in ("(a|x)*a(a|x){0,20}", "((a|x)*a(a|x){0,5}){1,3}", "[a-c]{2,9}x?"):
        compiled = compile_iregexp(pattern)
        for _ in range(30):
            text = "".join(random.choices("axbc", k=random.randint(0, 60)))
            results = set()
            for groups, chunk in ((10**9, 4096), (-1, 4096), (-1, 8)):
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(iregexp, "_DIRECT_GROUPS", groups)
                    patch.setattr(iregexp, "_CHUNK", chunk)
                    results.add(compiled.fullmatch(text))
            assert len(results) == 1, (pattern, text)


def test_one_compiled_pattern_matches_in_threads() -> None:
    from concurrent.futures import ThreadPoolExecutor

    compiled = compile_iregexp("(a|x)*a(a|x){0,12}")
    texts = ["ax" * n + "a" * (n % 5) for n in range(300)]
    expected = [compiled.fullmatch(text) for text in texts]
    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(compiled.fullmatch, texts * 4)) == expected * 4


def test_a_refusal_names_the_offset() -> None:
    with pytest.raises(IRegexpError) as caught:
        compile_iregexp("ab(c")
    assert caught.value.position == 4 and "offset 4" in str(caught.value)


def test_unicode_categories_match_by_general_category() -> None:
    assert compile_iregexp("\\p{Lu}\\p{Ll}*").fullmatch("\u00c9cole")
    assert not compile_iregexp("\\p{Lu}\\p{Ll}*").fullmatch("\u00e9cole")
    assert compile_iregexp("\\P{Nd}+").fullmatch("abc")
    assert compile_iregexp("[\\p{L}\\p{N}_]+").fullmatch("na\u00efve_1")
    assert compile_iregexp("\\p{L}").fullmatch("\u4e2d")


def test_compiled_patterns_are_cached() -> None:
    assert compile_iregexp("a+b") is compile_iregexp("a+b")


def test_from_value_fills_the_default_of_an_omitted_optional_field(
    tmp_path: Path,
) -> None:
    """The framework delivers values as committed; defaults come from reading through
    the schema (`validate`) or the bindings."""
    document = _doc(
        {
            "T": _struct(
                a={"type": "int"},
                limit={"type": "int", "optional": True, "default": 5},
                role={"type": "string", "optional": True, "default": "x"},
                note={"type": "string", "optional": True},
                items={
                    "type": "list",
                    "of": {"type": "int"},
                    "optional": True,
                    "default": [],
                },
            )
        },
        root="T",
    )
    path = tmp_path / "t.py"
    path.write_text(generate_bindings(schema_from_value(document), "t.json"), "utf-8")
    module = _import(path)
    omitted: dict[str, JsonValue] = {"a": 1}
    instance = module.BINDING.from_value("T", omitted)
    assert (instance.limit, instance.role, instance.note, instance.items) == (
        5,
        "x",
        None,
        (),
    )
    assert omitted == {"a": 1}  # the value as committed is not changed
    assert validate(schema_from_value(document), omitted) == {
        "a": 1,
        "limit": 5,
        "role": "x",
        "items": [],
    }


def test_a_field_is_omitted_only_when_it_is_the_default_by_type_and_value(
    tmp_path: Path,
) -> None:
    """`1`, `1.0` and `true` are three values in S1 although Python's `==` equates them."""
    document = _doc(
        {
            "T": _struct(
                n={"type": "number", "optional": True, "default": 1},
                f={"type": "float", "optional": True, "default": 0.0},
                i={"type": "int", "optional": True, "default": 1},
                items={
                    "type": "list",
                    "of": {"type": "number"},
                    "optional": True,
                    "default": [],
                },
            )
        },
        root="T",
    )
    path = tmp_path / "t.py"
    path.write_text(generate_bindings(schema_from_value(document), "t.json"), "utf-8")
    module = _import(path)
    binding = module.BINDING

    def encoded(**members: object) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], binding.to_value(module.T(**members)))

    assert encoded() == {}
    assert encoded(n=1) == {}  # the default itself is omitted
    value = encoded(n=1.0)
    assert value == {"n": 1.0} and type(value["n"]) is float
    decoded = binding.decode(module.T, binding.encode(module.T(n=1.0)))
    assert type(decoded.n) is float  # the receiver sees what was sent
    assert encoded(f=0.0) == {}
    assert str(encoded(f=-0.0)["f"]) == "-0.0"  # -0.0 is not 0.0
    assert encoded(items=[1.5]) == {"items": [1.5]}
    # A bool is no number, int or float: it is not taken for the default 1.
    for name in ("n", "i"):
        with pytest.raises(ValidationError):
            binding.to_value(module.T(**{name: True}))
    with pytest.raises(ValidationError):
        binding.to_value(module.T(f=False))


def test_a_malformed_type_is_a_document_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for bad in (["int"], {"a": 1}, 3, None):
        document = _doc({"T": _struct(a={"type": bad})})
        with pytest.raises(SchemaDocumentError) as caught:
            schema_from_value(cast(JsonValue, document))
        assert caught.value.pointer == "/types/T/fields/a/type"
    broken = tmp_path / "broken.json"
    broken.write_bytes(canonical_bytes(_doc({"T": _struct(a={"type": ["int"]})})))
    assert awere_main(["schema", "check", str(broken)]) == 1
    assert "/types/T/fields/a/type" in capsys.readouterr().out


# Named scalar types --------------------------------------------------------------------

_SCALARS = _doc(
    {
        "Ws": {"type": "string", "pattern": "ws-[0-9]{6}"},
        "Port": {"type": "int", "min": 1, "max": 65535},
        "Holder": _struct(
            id={"type": "Ws"},
            others={
                "type": "list",
                "of": {"type": "Ws"},
                "optional": True,
                "default": [],
            },
            ports={
                "type": "set",
                "of": {"type": "Port"},
                "optional": True,
                "default": [],
            },
            by_name={
                "type": "map",
                "of": {"type": "Ws"},
                "optional": True,
                "default": {},
            },
            port={"type": "Port", "optional": True, "default": 80},
        ),
    },
    root="Holder",
)


def test_a_scalar_type_is_parsed_and_usable_where_a_type_is() -> None:
    schema = schema_from_value(_SCALARS)
    assert schema.types["Ws"] == Primitive("string", Constraints(pattern="ws-[0-9]{6}"))
    assert schema.types["Port"] == Primitive("int", Constraints(min=1, max=65535))


@pytest.mark.parametrize("member", [{"min": 1}, {"max_length": 3}, {"pattern": "a"}])
def test_a_reference_to_a_named_type_takes_no_constraint_of_its_own(
    member: dict[str, JsonValue],
) -> None:
    document = _doc(
        {
            "Port": {"type": "int"},
            "Name": {"type": "string"},
            "H": _struct(port={"type": "Port", **member}, name={"type": "Name"}),
        },
        root="H",
    )
    with pytest.raises(SchemaDocumentError) as caught:
        schema_from_value(document)
    assert caught.value.pointer.startswith("/types/H/fields/port/")
    assert "put it on the definition" in str(caught.value)


def test_scalar_bindings_are_aliases_of_the_base_type_and_check_on_use(
    tmp_path: Path,
) -> None:
    path = tmp_path / "scalars.py"
    path.write_text(generate_bindings(schema_from_value(_SCALARS), "s.json"), "utf-8")
    text = path.read_text(encoding="utf-8")
    assert "type Ws = str" in text and "type Port = int" in text
    module = _import(path)
    holder = module.Holder(
        id="ws-000001", others=("ws-000002",), ports=frozenset({9, 3}), port=8080
    )
    data = holder.encode()
    assert json.loads(data) == {
        "id": "ws-000001",
        "others": ["ws-000002"],
        "ports": [3, 9],
        "port": 8080,
    }
    assert module.Holder.decode(data) == holder
    with pytest.raises(ValidationError) as caught:
        module.Holder(id="ws-1").encode()
    assert caught.value.pointer == "/id"
    with pytest.raises(ValidationError) as caught:
        module.BINDING.from_value("Holder", {"id": "ws-000001", "ports": [0]})
    assert caught.value.pointer == "/ports/0"
    with pytest.raises(ValidationError):
        module.Holder(id="ws-000001", others=("bad",)).encode()
    default = module.BINDING.from_value("Holder", {"id": "ws-000001"})
    assert default.port == 80


def _document_of(root: object) -> object:
    handle = root_of(root)
    assert handle is not None
    return handle.document()


@pytest.mark.parametrize(
    ("name", "type_name", "value"),
    [
        ("trajectory", "Position", [0, -1]),
        (
            "containment-report",
            None,
            {
                "format": "awere.wrong",
                "version": 1,
                "backend": "test",
                "level": "L2",
                "suite": "sha256:" + "0" * 64,
                "profiles": {},
                "backends": {},
                "probes": [],
            },
        ),
        ("directory-tree", None, {"format": "awere.wrong", "version": 1, "nodes": []}),
        (
            "directory-tree",
            None,
            {
                "format": "awere.directory-tree",
                "version": 1,
                "mode": 4096,
                "nodes": [],
            },
        ),
    ],
)
def test_builtin_schema_refuses_invalid_wire_value(name, type_name, value):
    path = Path(__file__).parents[2] / "spec/schema/awere/schemas" / f"{name}-1.0.json"
    schema = schema_from_value(json.loads(path.read_text()))
    with pytest.raises(ValidationError):
        validate(schema, value, type_name)
