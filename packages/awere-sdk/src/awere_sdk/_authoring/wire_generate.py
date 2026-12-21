"""Generate the SDK's private wire bindings from a schema document.

The SDK's host speaks the host protocol through these bindings (`awere_sdk._wire`):
frozen dataclasses with `encode` and `decode` to canonical JSON, which embed the
schema document and import only `awere_sdk._lang.wire`. They are written by the SDK's
development script (`packages/awere-sdk/tools/generate_modules.py`), checked in, and
compared with `spec/schema/awere/` by a test. Authors never use this form: their schemas
are `awere_sdk.Struct` and `awere_sdk.Union` classes.

Names. A named type keeps its name. A struct or union defined inline is named by its
path: the type (or `Root`), the field names and `Item` for the elements of a collection
(`MessageUsage`, `MessagePartsItem`), and a union variant adds its own name. Each variant
of a union is a class named by the union and the variant. The module reaches the
runtime through `import awere_sdk._lang.wire as _schema`, so a type may take any name of
that module (`Binding`, `ObjectReference`, ...); a name that the generated module binds
itself (`Literal`, `ClassVar`, `Self`, `BINDING`) gets a trailing underscore, and a name
that two types would share is refused. Descriptions and values reach the module only as
Python string literals, which escape every character.
"""

from __future__ import annotations

import json
import re

from awere_sdk._lang.bindings import python_name
from awere_sdk._lang.model import (
    EnumDef,
    Field,
    ListOf,
    MapOf,
    Named,
    ObjectDef,
    Primitive,
    Schema,
    SchemaType,
    SetOf,
    StructDef,
    UnionDef,
)
from awere_sdk.canonical import canonical_bytes

_PYTHON = {
    "bool": "bool",
    "int": "int",
    "float": "float",
    "number": "int | float",
    "string": "str",
    "any": "_schema.JsonValue",
}
_RESERVED_NAMES = frozenset({"Literal", "ClassVar", "Self", "BINDING"})
"""Names that the generated module binds itself (CamelCase ones; the rest are lower case
or upper case with underscores, which a type name never is)."""
_FIELD_RESERVED = {"encode", "decode"}
_LINE_BREAKS = {
    "\u0085": "\\u0085",
    " ": "\\u2028",
    " ": "\\u2029",
}


def _text(value: str) -> str:
    """A Python string literal, double-quoted; no character is left unescaped that a
    reader of source text might take for a line break."""
    literal = json.dumps(value, ensure_ascii=False)
    for char, escape in _LINE_BREAKS.items():
        literal = literal.replace(char, escape)
    return literal


def _lit(value: object) -> str:
    """A Python literal; strings use double quotes."""
    if isinstance(value, str):
        return _text(value)
    return repr(value)


def _comment(value: str) -> str:
    """Text safe to put after a ``#``: one line of printable characters."""
    return "".join(char if char.isprintable() else "?" for char in value)


class _Names:
    """The Python names of a schema's classes and type aliases, by location."""

    def __init__(self, schema: Schema) -> None:
        self.schema = schema
        self.used: dict[str, str] = {}
        """Python name -> the location of the type that has it."""
        self.classes: dict[str, str] = {}
        """Location -> class name, for structs and union variants."""
        self.aliases: dict[str, str] = {}
        """Location -> name of the alias of a union, or of a named type that is not a
        struct."""
        for name, definition in schema.types.items():
            self.add(definition, f"/types/{name}", (name,))
        if schema.root is not None and not isinstance(schema.root, Named):
            self.add(schema.root, "/root", ("Root",))

    def claim(self, name: str, location: str) -> str:
        while name in _RESERVED_NAMES:
            name += "_"
        if name in self.used:
            raise ValueError(
                f"the bindings would name two types {name!r}: {self.used[name]} and"
                f" {location}; rename a field, a variant or a type"
            )
        self.used[name] = location
        return name

    def add(
        self, expression: SchemaType, location: str, parts: tuple[str, ...]
    ) -> None:
        """Name what `expression` (at `location`, reached by `parts`) defines."""
        stem = "".join([parts[0], *(_camel(part) for part in parts[1:])])
        named = location.count("/") == 2
        if isinstance(expression, StructDef):
            self.classes[location] = self.claim(stem, location)
            for key, member in expression.fields.items():
                self.add(member.type, f"{location}/fields/{key}", (*parts, key))
            return
        if isinstance(expression, UnionDef):
            self.aliases[location] = self.claim(stem, location)
            for key, member in expression.common.items():
                self.add(member.type, f"{location}/common/{key}", (*parts, key))
            for tag, variant in sorted(expression.variants.items()):
                variant_at = f"{location}/variants/{tag}"
                self.classes[variant_at] = self.claim(stem + _camel(tag), variant_at)
                for key, member in variant.fields.items():
                    self.add(
                        member.type, f"{variant_at}/fields/{key}", (*parts, tag, key)
                    )
            return
        if named:
            self.aliases[location] = self.claim(stem, location)
        if isinstance(expression, (ListOf, SetOf, MapOf)):
            self.add(expression.of, f"{location}/of", (*parts, "item"))

    def python_type(self, expression: SchemaType, location: str) -> str:
        match expression:
            case Primitive(name=name):
                return _PYTHON[name]
            case Named(name=name):
                at = f"/types/{name}"
                return self.aliases[at] if at in self.aliases else self.classes[at]
            case ListOf(of=item):
                return f"tuple[{self.python_type(item, location + '/of')}, ...]"
            case SetOf(of=item):
                return f"frozenset[{self.python_type(item, location + '/of')}]"
            case MapOf(of=item):
                return f"dict[str, {self.python_type(item, location + '/of')}]"
            case ObjectDef():
                return "_schema.ObjectReference | _schema.ObjectLike"
            case EnumDef(values=values):
                return f"Literal[{', '.join(_lit(value) for value in values)}]"
            case StructDef():
                return self.classes[location]
            case UnionDef():
                return self.aliases[location]
        raise AssertionError(expression)


def _field_line(names: _Names, field: Field, location: str) -> str:
    if field.name in _FIELD_RESERVED:
        raise ValueError(f"field name {field.name!r} is reserved by the bindings")
    expression = field.type
    annotation = names.python_type(expression, location)
    name = python_name(field.name)
    if not field.optional:
        return f"    {name}: {annotation}"
    default = field.default
    if isinstance(expression, Named):
        expression = names.schema.types[expression.name]
    portable = isinstance(expression, Primitive) and expression.name == "any"
    if default is None:
        return (
            f"    {name}: {annotation if portable else annotation + ' | None'} = None"
        )
    if isinstance(expression, ListOf):
        return f"    {name}: {annotation} = ()"
    if isinstance(expression, SetOf):
        return f"    {name}: {annotation} = frozenset()"
    if isinstance(expression, MapOf):
        return f"    {name}: {annotation} = field(default_factory=dict)"
    if isinstance(default, (list, dict)):
        return f"    {name}: {annotation} = field(default_factory=lambda: {default!r})"
    return f"    {name}: {annotation} = {_lit(default)}"


def _class(
    names: _Names,
    class_name: str,
    key: str,
    fields: list[tuple[Field, str]],
    description: str,
    tag: tuple[str, str] | None = None,
) -> list[str]:
    lines = [
        "@dataclass(frozen=True, kw_only=True)",
        f"class {class_name}:",
        f"    {_text(description)}" if description else f'    """{class_name}."""',
        f"    _schema_key: ClassVar[str] = {_lit(key)}",
    ]
    if tag is not None:
        tag_name, variant = tag
        lines.append(f"    {python_name(tag_name)}: ClassVar[str] = {_lit(variant)}")
    taken = {} if tag is None else {python_name(tag[0]): tag[0]}
    for field, _ in fields:
        attribute = python_name(field.name)
        if attribute in taken:
            raise ValueError(
                f"the fields {taken[attribute]!r} and {field.name!r} of {class_name} "
                f"are both the Python attribute {attribute!r}; rename one of them"
            )
        taken[attribute] = field.name
    lines.extend(_field_line(names, field, location) for field, location in fields)
    lines += [
        "",
        "    def encode(self) -> bytes:",
        "        return _BINDING.encode(self)",
        "",
        "    @classmethod",
        "    def decode(cls, data: bytes) -> Self:",
        "        return _BINDING.decode(cls, data)",
    ]
    return lines


def _camel(tag: str) -> str:
    return "".join(part.capitalize() for part in re.split(r"[_-]", tag))


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def generate_bindings(schema: Schema, source: str) -> str:
    """The text of the bindings module for `schema`; `source` is named in a comment."""
    document = canonical_bytes(schema.document).decode("utf-8")
    names = _Names(schema)
    out = [
        '"""Bindings for schema '
        f'{schema.id} {schema.version}, generated by the SDK development script."""',
        "",
        f"# Generated from {_comment(source)} ({schema.digest}). Do not edit.",
        "# ruff: noqa: F401",
        "# fmt: off",
        "",
        "from __future__ import annotations",
        "",
        "from dataclasses import dataclass, field",
        "from typing import ClassVar, Literal, Self, cast",
        "",
        "import awere_sdk._lang.wire as _schema",
        "",
        f"SCHEMA_DIGEST = {schema.digest!r}",
        f"_DOCUMENT = {document!r}",
        "",
    ]
    classes: list[tuple[str, str]] = []
    for name, definition in sorted(schema.types.items()):
        _emit(names, f"/types/{name}", definition, out, classes)
    if schema.root is not None and not isinstance(schema.root, Named):
        _emit(names, "/root", schema.root, out, classes)
    out += [
        "_BINDING = _schema.Binding(",
        "    _schema.parse_schema(_DOCUMENT.encode()),",
        "    {",
    ]
    out += [f"        {_lit(key)}: {cls}," for key, cls in classes]
    out += ["    },", ")", "", "BINDING = _BINDING", ""]
    return "\n".join(out)


def generate_document(schema: Schema, source: str) -> str:
    """The text of a module that holds only the document of `schema`: an older minor
    version that a connection may negotiate, with no bindings of its own."""
    document = canonical_bytes(schema.document).decode("utf-8")
    return "\n".join(
        [
            f'"""The document of schema {schema.id} {schema.version}, generated by the SDK development script."""',
            "",
            f"# Generated from {_comment(source)} ({schema.digest}). Do not edit.",
            "# fmt: off",
            "",
            f"SCHEMA_DIGEST = {schema.digest!r}",
            f"DOCUMENT = {document!r}",
            "",
        ]
    )


def _emit(
    names: _Names,
    location: str,
    expression: SchemaType,
    out: list[str],
    classes: list[tuple[str, str]],
) -> None:
    """The definitions of a named type or the root, and of what is inline in it."""
    if location in names.aliases and not isinstance(expression, UnionDef):
        alias = names.aliases[location]
        out += [f"type {alias} = {names.python_type(expression, location)}", "", ""]
    _emit_inline(names, location, expression, out, classes)


def _emit_inline(
    names: _Names,
    location: str,
    expression: SchemaType,
    out: list[str],
    classes: list[tuple[str, str]],
) -> None:
    if isinstance(expression, StructDef):
        class_name = names.classes[location]
        members = [
            (field, f"{location}/fields/{key}")
            for key, field in expression.fields.items()
        ]
        out += _class(names, class_name, location, members, expression.description)
        out += ["", ""]
        classes.append((location, class_name))
        for field, at in members:
            _emit_inline(names, at, field.type, out, classes)
    elif isinstance(expression, UnionDef):
        _emit_union(names, location, expression, out, classes)
    elif isinstance(expression, (ListOf, SetOf, MapOf)):
        _emit_inline(names, f"{location}/of", expression.of, out, classes)


def _emit_union(
    names: _Names,
    location: str,
    expression: UnionDef,
    out: list[str],
    classes: list[tuple[str, str]],
) -> None:
    common = [
        (field, f"{location}/common/{key}") for key, field in expression.common.items()
    ]
    variant_names = []
    for tag, variant in sorted(expression.variants.items()):
        variant_at = f"{location}/variants/{tag}"
        class_name = names.classes[variant_at]
        own = [
            (field, f"{variant_at}/fields/{key}")
            for key, field in variant.fields.items()
        ]
        out += _class(
            names,
            class_name,
            variant_at,
            [*common, *own],
            expression.description,
            tag=(expression.by, tag),
        )
        out += ["", ""]
        classes.append((variant_at, class_name))
        variant_names.append(class_name)
    alias = names.aliases[location]
    out += [f"type {alias} = {' | '.join(variant_names)}", "", ""]
    if location.count("/") == 2 or location == "/root":
        target = "/root" if location == "/root" else location.split("/")[2]
        function = "root" if location == "/root" else _snake(target)
        out += [
            f"def decode_{function}(data: bytes) -> {alias}:",
            f"    return cast({_lit(alias)}, _BINDING.decode_type({_lit(target)}, data))",
            "",
            "",
        ]
    for field, at in common:
        _emit_inline(names, at, field.type, out, classes)
    for tag, variant in sorted(expression.variants.items()):
        for key, field in variant.fields.items():
            _emit_inline(
                names,
                f"{location}/variants/{tag}/fields/{key}",
                field.type,
                out,
                classes,
            )
