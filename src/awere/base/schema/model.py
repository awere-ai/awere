"""Schema model: versions, types and the parsed form of a document.

The parsed form (`Schema`) is built and checked by `awere.base.schema.document`; the
validator and the binding generator read it. Spec S3 3.2, S5 5.5.2.

Every position that holds a type (a field, an element, the root, a named definition) is
one `SchemaType`: a base type (`Primitive`), a reference to a named type (`Named`), or a
definition (`EnumDef`, `StructDef`, `UnionDef`, `ListOf`, `SetOf`, `MapOf`, `ObjectDef`)
that may stand inline anywhere. The value constraints sit with the type they constrain.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from awere.base.canonical import JsonValue

BASE_TYPES = frozenset({"bool", "int", "float", "number", "string", "any"})
"""The base types of the language (spec/schema/README.md)."""
CONSTRUCTORS = frozenset({"struct", "enum", "union", "list", "set", "map", "object"})
"""The values of `type` that define a structure instead of naming one."""

TYPE_NAME = re.compile(r"[A-Z][A-Za-z0-9]*", re.ASCII)
FIELD_NAME = re.compile(r"[a-z][a-z0-9_]*", re.ASCII)
_VERSION_TEXT = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", re.ASCII)
MEDIA_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*")
ROOT_LOCATION = "/root"
"""The location of the root type, which is also its name in `Schema.resolve`."""


@dataclass(frozen=True)
class Version:
    """A schema version `major.minor`."""

    major: int
    minor: int

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}"


def parse_version(text: str) -> Version:
    """Parse ``"major.minor"`` (decimal, no leading zeros)."""
    if not isinstance(text, str) or _VERSION_TEXT.fullmatch(text) is None:
        raise ValueError(f"schema version {text!r} is not 'major.minor'")
    major, minor = text.split(".")
    return Version(int(major), int(minor))


@dataclass(frozen=True)
class Constraints:
    """The value constraints of a type; `None` is "not constrained".

    `min` and `max` bound an `int`, `float` or `number` (inclusive) and have the type's
    literal form; `min_length` and `max_length` bound the code points of a `string` or
    the elements of a `list`, `set` or `map`; `pattern` is an I-Regexp (RFC 9485) that
    must match a whole `string`.
    """

    min: int | float | None = None
    max: int | float | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None


# Types ---------------------------------------------------------------------------------
# Every type has a `description` (empty if the document has none); it is documentation
# only: it takes no part in validation or in the compatibility of two versions.


@dataclass(frozen=True)
class Primitive:
    """A base type: `bool`, `int`, `float`, `number`, `string` or `any`."""

    name: str
    constraints: Constraints | None = None
    description: str = ""


@dataclass(frozen=True)
class Named:
    """A reference to a type of `Schema.types`; it takes no constraints."""

    name: str
    description: str = ""


@dataclass(frozen=True)
class ListOf:
    of: SchemaType
    constraints: Constraints | None = None
    """Only `min_length` and `max_length`."""
    description: str = ""


@dataclass(frozen=True)
class SetOf:
    of: SchemaType
    constraints: Constraints | None = None
    description: str = ""


@dataclass(frozen=True)
class MapOf:
    of: SchemaType
    constraints: Constraints | None = None
    description: str = ""


@dataclass(frozen=True)
class ObjectDef:
    media_types: tuple[str, ...]
    description: str = ""


@dataclass(frozen=True)
class EnumDef:
    values: tuple[str, ...]
    description: str = ""


@dataclass(frozen=True)
class Field:
    """A member of a struct, or a common or variant member of a union."""

    name: str
    type: SchemaType
    optional: bool
    default: JsonValue
    """The portable default; None (null) means "no value" for an optional field."""

    @property
    def description(self) -> str:
        return self.type.description


@dataclass(frozen=True)
class StructDef:
    fields: Mapping[str, Field]
    description: str = ""


@dataclass(frozen=True)
class UnionDef:
    by: str
    """The member of a value that names its variant."""
    common: Mapping[str, Field]
    variants: Mapping[str, StructDef]
    description: str = ""


type SchemaType = (
    Primitive
    | Named
    | ListOf
    | SetOf
    | MapOf
    | ObjectDef
    | EnumDef
    | StructDef
    | UnionDef
)


@dataclass(frozen=True)
class Schema:
    id: str
    version: Version
    root: SchemaType | None
    types: Mapping[str, SchemaType]
    document: JsonValue
    digest: str

    def resolve(self, name: str | None = None) -> SchemaType:
        """The type of a named definition, or the root for ``None`` or ``"/root"``.

        Raises:
            ValueError: If the schema has no such type.
        """
        if name is None or name == ROOT_LOCATION:
            if self.root is None:
                raise ValueError(f"schema {self.id} has no root")
            return self.root
        found = self.types.get(name)
        if found is None:
            raise ValueError(f"schema {self.id} has no type {name!r}")
        return found


def fields_of(definition: UnionDef, variant: str) -> dict[str, Field]:
    """The common fields of a union followed by those of one variant."""
    return {**definition.common, **definition.variants[variant].fields}


def locate(schema: Schema, location: str) -> tuple[SchemaType, str | None]:
    """The type at a location of the document, given as a JSON pointer.

    The locations are ``/root``, ``/types/NAME`` and, below a struct or a union,
    ``.../fields/NAME``, ``.../common/NAME``, ``.../variants/NAME/fields/NAME``, and
    below a collection ``.../of``. ``.../variants/NAME`` is a variant, a struct that
    belongs to its union: the result is the union and the variant's name. Any other
    location gives its type and ``None``. The bindings key their classes by location.

    Raises:
        KeyError: If the schema has no such location.
    """
    tokens = location.split("/")
    if tokens[:2] == ["", "root"]:
        current, index = schema.root, 2
    elif tokens[:2] == ["", "types"] and len(tokens) >= 3:
        current, index = schema.types[tokens[2]], 3
    else:
        raise KeyError(location)
    count = len(tokens)
    while index < count:
        if current is None:
            raise KeyError(location)
        step = tokens[index]
        has_name = index + 1 < count
        if step == "of" and isinstance(current, (ListOf, SetOf, MapOf)):
            current, index = current.of, index + 1
        elif step == "fields" and isinstance(current, StructDef) and has_name:
            current, index = current.fields[tokens[index + 1]].type, index + 2
        elif step == "common" and isinstance(current, UnionDef) and has_name:
            current, index = current.common[tokens[index + 1]].type, index + 2
        elif step == "variants" and isinstance(current, UnionDef) and has_name:
            variant = current.variants[tokens[index + 1]]
            index += 2
            if index == count:
                return current, tokens[index - 1]
            if tokens[index] != "fields" or index + 1 >= count:
                raise KeyError(location)
            current, index = variant.fields[tokens[index + 1]].type, index + 2
        else:
            raise KeyError(location)
    if current is None:
        raise KeyError(location)
    return current, None
