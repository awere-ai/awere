"""The schema language in Python: the mapping, descriptions, the forms
that have no language form, and validation when built and encoded."""

from __future__ import annotations

import inspect
import re
import sys
import textwrap
import types
import typing
from typing import Annotated, Any, Literal

import pytest

import awere_sdk as sdk
from awere_sdk._errors import SchemaPythonError
from awere_sdk._schemas import model_of, root_of, validate_json


def document(root: object) -> dict[str, Any]:
    found = root_of(root)
    assert found is not None
    return found.document()


def body(root: object) -> dict[str, Any]:
    """The document without its fixed members."""
    return {
        k: v
        for k, v in document(root).items()
        if k not in ("format", "format_version", "id", "version")
    }


type Square = Annotated[str, sdk.Pattern("[a-h][1-8]")]
type Level = Literal["hard", "easy"]


@sdk.schema(id="t.move", version="1.0", description="Moves.")
class Move(sdk.Struct):
    """A move."""

    source: Square
    target: Square
    level: Level = "easy"
    note: str | None = None
    comment: str = sdk.field(default="", doc="Free text.")


@sdk.schema(id="t.observation", version="1.0")
class Observation(sdk.Union, by="kind"):
    """What a player is told."""

    turn: Annotated[int, sdk.Min(0)]


class Board(Observation, variant="board"):
    """The board."""

    squares: dict[str, Level] = {}
    image: Annotated[sdk.Object, sdk.MediaTypes("image/png")] | None = None


class Over(Observation, variant="over"):
    winner: Literal["black", "white"]


def test_a_struct_root_exports_its_named_types() -> None:
    assert body(Move) == {
        "description": "Moves.",
        "root": {"type": "Move"},
        "types": {
            "Level": {"type": "enum", "values": ["easy", "hard"]},
            "Move": {
                "type": "struct",
                "description": "A move.",
                "fields": {
                    "comment": {
                        "type": "string",
                        "optional": True,
                        "default": "",
                        "description": "Free text.",
                    },
                    "level": {"type": "Level", "optional": True, "default": "easy"},
                    "note": {"type": "string", "optional": True},
                    "source": {"type": "Square"},
                    "target": {"type": "Square"},
                },
            },
            "Square": {"type": "string", "pattern": "[a-h][1-8]"},
        },
    }


def test_a_union_is_a_base_class_with_variant_subclasses() -> None:
    assert body(Observation)["types"]["Observation"] == {
        "type": "union",
        "by": "kind",
        "description": "What a player is told.",
        "common": {"turn": {"type": "int", "min": 0}},
        "variants": {
            "board": {
                "description": "The board.",
                "fields": {
                    "image": {
                        "type": "object",
                        "media_types": ["image/png"],
                        "optional": True,
                    },
                    "squares": {
                        "type": "map",
                        "of": {"type": "Level"},
                        "optional": True,
                        "default": {},
                    },
                },
            },
            "over": {
                "fields": {"winner": {"type": "enum", "values": ["black", "white"]}}
            },
        },
    }


def test_values_are_validated_when_built_and_encoded() -> None:
    move = Move(source="e2", target="e4")
    assert move.encode() == b'{"source":"e2","target":"e4"}'
    assert Move.decode(move.encode()) == move
    with pytest.raises(sdk.SchemaError) as error:
        Move(source="z9", target="e4")
    assert error.value.pointer == "/source"
    with pytest.raises(sdk.SchemaError) as union:
        Over(turn=-1, winner="black")
    assert union.value.pointer == "/turn"
    with pytest.raises(sdk.SchemaError, match="build one of its variants"):
        Observation(turn=1)


def test_a_union_decodes_to_the_variant_class() -> None:
    value = Observation.decode(b'{"kind":"over","turn":3,"winner":"black"}')
    assert value == Over(turn=3, winner="black")
    board = Observation.decode(b'{"kind":"board","turn":0}')
    assert isinstance(board, Board) and board.squares == {}


def test_instances_are_frozen_and_keyword_only() -> None:
    move = Move(source="a1", target="a2")
    with pytest.raises(AttributeError):
        move.source = "b1"  # type: ignore[misc]
    with pytest.raises(TypeError):
        Move("a1", "a2")  # type: ignore[misc]


def test_alias_roots() -> None:
    score = sdk.alias("t.score", "1.0", int, description="A score.")
    assert body(score) == {
        "description": "A score.",
        "root": {"type": "int"},
        "types": {},
    }
    tags = sdk.alias("t.tags", "1.0", Annotated[frozenset[Square], sdk.MaxLength(4)])
    assert body(tags) == {
        "root": {"type": "set", "of": {"type": "Square"}, "max_length": 4},
        "types": {"Square": {"type": "string", "pattern": "[a-h][1-8]"}},
    }
    number = sdk.alias("t.number", "1.0", int | float)
    assert body(number)["root"] == {"type": "number"}
    anything = sdk.alias("t.any", "1.0", sdk.JsonValue)
    assert body(anything)["root"] == {"type": "any"}
    blob = sdk.alias(
        "t.blob", "1.0", Annotated[sdk.Object, sdk.MediaTypes("b/b", "a/a")]
    )
    assert body(blob)["root"] == {"type": "object", "media_types": ["a/a", "b/b"]}
    moves = sdk.alias("t.moves", "1.0", list[Annotated[Move, sdk.Doc("one move")]])
    assert body(moves)["root"] == {
        "type": "list",
        "of": {"type": "Move", "description": "one move"},
    }


def test_a_library_has_no_root() -> None:
    library = sdk.library("t.lib", "1.0", types=(Move, Level))
    assert "root" not in body(library)
    assert set(body(library)["types"]) == {"Level", "Move", "Square"}


@sdk.schema(id="t.inline", version="1.0", inline=True)
class Inline(sdk.Struct, inline=True):
    """An inline root."""

    usage: Usage


class Usage(sdk.Struct, inline=True):
    """How much."""

    tokens: Annotated[int, sdk.Min(0)]


def test_inline_classes_stand_where_they_are_used() -> None:
    assert body(Inline) == {
        "root": {
            "type": "struct",
            "description": "An inline root.",
            "fields": {
                "usage": {
                    "type": "struct",
                    "description": "How much.",
                    "fields": {"tokens": {"type": "int", "min": 0}},
                }
            },
        },
        "types": {},
    }


class None_(sdk.Struct, name="None"):
    class_: int = sdk.field(name="class")


def test_names_that_python_cannot_use() -> None:
    holder = sdk.alias("t.names", "1.0", list[None_])
    assert body(holder)["types"] == {
        "None": {"type": "struct", "fields": {"class": {"type": "int"}}}
    }
    assert validate_json(holder, [{"class": 1}]) == [{"class": 1}]


def test_a_float_field_given_an_int_default_exports_a_float() -> None:
    class Ratio(sdk.Struct):
        value: float = 1

    exported = body(sdk.alias("t.ratio", "1.0", Ratio))
    assert exported["types"]["Ratio"]["fields"]["value"]["default"] == 1.0
    assert type(exported["types"]["Ratio"]["fields"]["value"]["default"]) is float


@pytest.mark.parametrize(
    ("annotation", "fix"),
    [
        (list[int | None], "an element or a root is never None"),
        (tuple[int, str], "has no form"),
        (bytes, "has no form"),
        (dict[int, str], "keys are text"),
        (set[str], "frozenset"),
        (Literal[1], "enum of text values"),
        (Annotated[sdk.Object, sdk.Min(1)], "media types"),
        (Annotated[Move, sdk.Min(1)], "a reference takes no constraint"),
        (Annotated[bool, sdk.Pattern("x")], "does not apply to bool"),
        (int | str, "use an sdk.Union"),
    ],
)
def test_python_forms_without_a_language_form_are_refused(
    annotation: object, fix: str
) -> None:
    with pytest.raises(SchemaPythonError, match=fix):
        sdk.alias("t.bad", "1.0", annotation).document()


def test_an_optional_field_needs_none_as_its_default() -> None:
    class Bad(sdk.Struct):
        x: int | None

    with pytest.raises(SchemaPythonError, match="give it `= None`"):
        sdk.alias("t.bad", "1.0", Bad).document()


def test_two_classes_with_one_name_clash() -> None:
    def make() -> type:
        class Move(sdk.Struct):
            n: int

        return Move

    other = make()
    both = sdk.library("t.clash", "1.0", types=(Move, other))
    with pytest.raises(SchemaPythonError) as error:
        both.document()
    assert error.value.code == "schema_name_clash"


def test_an_inline_class_used_twice_is_refused() -> None:
    class Twice(sdk.Struct):
        a: Usage
        b: Usage

    with pytest.raises(SchemaPythonError, match="drop inline=True"):
        sdk.alias("t.twice", "1.0", Twice).document()


def test_class_forms_that_are_refused_at_once() -> None:
    with pytest.raises(SchemaPythonError, match="never subclassed"):

        class Sub(Move):  # type: ignore[misc]
            pass

    with pytest.raises(SchemaPythonError, match="never subclassed"):

        class Deeper(Board, variant="deeper"):  # type: ignore[misc]
            pass

    with pytest.raises(SchemaPythonError, match="by="):

        class NoBy(sdk.Union):
            pass

    with pytest.raises(SchemaPythonError, match="once"):

        class Twice(sdk.Struct, doc="one"):
            """two"""


def test_a_meaningless_spelling_is_never_exported() -> None:
    """The exporter writes the normal form because the language refuses the other forms."""
    text = str(document(Move)) + str(document(Observation))
    for spelling in ("'optional': False", "'default': None", "'description': ''"):
        assert spelling not in text


def test_the_documents_digest_and_validation_stay_internal() -> None:
    """Authors use schema classes. Document digests and raw JSON validation
    belong to the SDK's internal schema implementation."""
    import importlib.util

    assert importlib.util.find_spec("awere_sdk.schema") is None
    found = root_of(Move)
    assert found is not None and found.digest.startswith("sha256:")
    assert validate_json(Move, {"source": "a1", "target": "a2"}) == {
        "source": "a1",
        "target": "a2",
        "level": "easy",
        "comment": "",
    }
    with pytest.raises(sdk.SchemaError) as error:
        validate_json(Move, {"source": "a1"})
    assert error.value.pointer == "/target"


def test_the_decorator_is_a_function() -> None:
    @sdk.schema(id="t.late", version="1.0")
    class Late(sdk.Struct):
        n: int

    assert document(Late)["id"] == "t.late"


def test_classes_without_postponed_annotations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A module without `from __future__ import annotations` (the template's
    `schemas.py`): on Python 3.14 a class's `__dict__` holds no `__annotations__`
    (PEP 649), and the SDK reads them through `annotationlib`."""
    source = textwrap.dedent(
        """
        from typing import ClassVar
        import awere_sdk as sdk

        class First(sdk.Struct):
            n: int

        @sdk.schema(id="t.eager", version="1.0")
        class Eager(sdk.Struct):
            limit: ClassVar[int] = 3
            squares: dict[str, int] = {}
            comment: str = sdk.field(default="", doc="Free text.")
            later: "Later | None" = None
            first: First | None = None

        class Later(sdk.Struct):
            n: int
        """
    )
    module = types.ModuleType("eager_module")
    monkeypatch.setitem(sys.modules, "eager_module", module)
    exec(compile(source, "eager_module", "exec", dont_inherit=True), module.__dict__)
    eager = module.Eager
    assert body(eager)["types"]["Eager"]["fields"] == {
        "comment": {
            "type": "string",
            "optional": True,
            "default": "",
            "description": "Free text.",
        },
        "first": {"type": "First", "optional": True},
        "later": {"type": "Later", "optional": True},
        "squares": {
            "type": "map",
            "of": {"type": "int"},
            "optional": True,
            "default": {},
        },
    }
    first, second = eager(), eager()
    assert first.squares == {} and first.squares is not second.squares
    assert eager.limit == 3


type Blob = sdk.JsonValue


@sdk.schema(id="t.anything", version="1.0")
class Anything(sdk.Struct):
    x: sdk.JsonValue
    y: sdk.JsonValue | sdk.Absent = sdk.ABSENT
    z: sdk.JsonValue = {"a": 1}
    b: Blob | sdk.Absent = sdk.ABSENT


def test_null_and_absent_of_any_fields_are_apart() -> None:
    """In an `any` field None is JSON null; an optional one without a default is
    left out with sdk.ABSENT, its default."""
    assert body(Anything)["types"]["Anything"]["fields"] == {
        "b": {"type": "Blob", "optional": True},
        "x": {"type": "any"},
        "y": {"type": "any", "optional": True},
        "z": {"type": "any", "optional": True, "default": {"a": 1}},
    }
    bare = Anything(x=None)
    assert bare.y is sdk.ABSENT and bare.b is sdk.ABSENT
    assert bare.encode() == b'{"x":null}'
    nulls = Anything(x=None, y=None, z=None, b=None)
    assert nulls.encode() == b'{"b":null,"x":null,"y":null,"z":null}'
    for text in (
        b'{"x":null}',
        b'{"b":null,"x":null,"y":null,"z":null}',
        b'{"x":[null],"y":{"k":null}}',
    ):
        decoded = Anything.decode(text)
        assert decoded.encode() == text
    decoded = Anything.decode(b'{"x":null}')
    assert decoded == bare and decoded.z == {"a": 1}
    assert Anything.decode(b'{"x":1,"y":null}').y is None
    assert validate_json(Anything, {"x": None}) == {"x": None, "z": {"a": 1}}
    with pytest.raises(sdk.SchemaError, match="required") as required:
        Anything(x=sdk.ABSENT)
    assert required.value.pointer == "/x"
    with pytest.raises(sdk.SchemaError, match="optional `any` field without a"):
        Anything(x=1, z=sdk.ABSENT)
    with pytest.raises(sdk.SchemaError, match="not a portable value") as inside:
        Anything(x=[sdk.ABSENT])
    assert inside.value.pointer == "/x/0"
    with pytest.raises(sdk.SchemaError, match="sdk.ABSENT stands only"):
        model_of(sdk.alias("t.any-root", "1.0", sdk.JsonValue)).codec.to_value(
            sdk.ABSENT
        )
    with pytest.raises(sdk.SchemaError, match="optional `any` field without a"):
        Move(source="a1", target="a2", note=sdk.ABSENT)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("source", "fix"),
    [
        ("x: sdk.JsonValue = None", "never a default"),
        ("x: sdk.JsonValue | None = None", "never a default"),
        ("x: sdk.JsonValue = sdk.ABSENT", "typed `sdk.JsonValue | sdk.Absent`"),
        ("x: sdk.JsonValue | sdk.Absent = 1", "give it `= sdk.ABSENT`"),
        ("x: sdk.JsonValue | sdk.Absent", "give it `= sdk.ABSENT`"),
        ("x: int | sdk.Absent = sdk.ABSENT", "belongs to an optional `any` field"),
        ("x: int = sdk.ABSENT", "belongs to an optional `any` field"),
    ],
)
def test_the_spellings_of_absence_that_are_refused(
    source: str, fix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = types.ModuleType("absence_case")
    monkeypatch.setitem(sys.modules, "absence_case", module)
    exec(
        f"import awere_sdk as sdk\nclass Bad(sdk.Struct):\n    {source}\n",
        module.__dict__,
    )
    with pytest.raises(SchemaPythonError, match=re.escape(fix)):
        sdk.alias("t.bad", "1.0", module.Bad).document()


def test_a_variant_defined_after_its_union_was_used_belongs_to_it() -> None:
    """Building or encoding a value before the last variant is defined does not
    freeze the union's variants."""

    @sdk.schema(id="t.late-union", version="1.0")
    class Shown(sdk.Union, by="kind"):
        turn: int

    class First(Shown, variant="first"):
        pass

    start = First(turn=0)
    assert start.encode() == b'{"kind":"first","turn":0}'
    assert set(document(Shown)["types"]["Shown"]["variants"]) == {"first"}

    class Second(Shown, variant="second"):
        winner: str

    assert Second(turn=1, winner="w").encode() == (
        b'{"kind":"second","turn":1,"winner":"w"}'
    )
    assert set(document(Shown)["types"]["Shown"]["variants"]) == {"first", "second"}
    assert Shown.decode(b'{"kind":"second","turn":2,"winner":"v"}') == Second(
        turn=2, winner="v"
    )


def test_the_public_names_report_the_schemas_package_as_their_module() -> None:
    """An origin that messages and the class name in a state show (its parts are
    internal)."""
    for name in (
        "Doc",
        "Max",
        "MaxLength",
        "MediaTypes",
        "Min",
        "MinLength",
        "Name",
        "Pattern",
        "Schema",
        "Struct",
        "Union",
        "alias",
        "field",
        "library",
        "schema",
    ):
        assert getattr(sdk, name).__module__ == "awere_sdk._schemas", name


def test_field_keeps_its_overloads_under_the_preserved_module() -> None:
    overloads = typing.get_overloads(sdk.field)
    assert len(overloads) == 2
    assert all(o.__module__ == "awere_sdk._schemas" for o in overloads)
    assert [set(inspect.signature(o).parameters) for o in overloads] == [
        {"default", "doc", "name"},
        {"doc", "name"},
    ]


def test_schema_model_is_not_public() -> None:
    assert not hasattr(sdk.Schema, "model")
    assert "model_of" not in dir(sdk)
