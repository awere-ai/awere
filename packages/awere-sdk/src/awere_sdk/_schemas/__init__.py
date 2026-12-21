"""The schema language in Python (`spec/schema/README.md`).

A schema is a class: `sdk.Struct` for a struct and `sdk.Union` for a union (the base
class is the union, each subclass with `variant=` a variant). `@sdk.schema(id=,
version=)` makes a class the root of a schema document; `sdk.alias` makes any other
type expression a root, and `sdk.library` a document without one. Constraints and
descriptions of a type position go in `Annotated[...]`; a field's own description and
wire name in `sdk.field(...)`.

The SDK exports the JSON document of a root from the classes (`Schema.document`), loads
it with its own implementation of the language, and converts between instances and
JSON values through it (`Codec`). Schema instances are validated when they are built
and when they are encoded.

The package has four parts: `metadata` (what a declaration records), `conversion` (values),
`export` (documents) and `declarations` (what an author writes), each depending on those
before it. The public names keep this package as their module: messages and the class
name that a state records show it.
"""

from __future__ import annotations

import typing

from awere_sdk._schemas.conversion import Codec, has_objects, references
from awere_sdk._schemas.declarations import (
    Schema,
    Struct,
    Union,
    alias,
    base_of,
    codec_of,
    field,
    json_form,
    library,
    model_of,
    namespace,
    root_of,
    schema,
    validate_json,
)
from awere_sdk._schemas.metadata import (
    Doc,
    Max,
    MaxLength,
    MediaTypes,
    Min,
    MinLength,
    Name,
    Pattern,
)

__all__ = [
    "Codec",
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
    "base_of",
    "codec_of",
    "field",
    "has_objects",
    "json_form",
    "library",
    "model_of",
    "namespace",
    "references",
    "root_of",
    "schema",
    "validate_json",
]

for _public in (
    Doc,
    Max,
    MaxLength,
    MediaTypes,
    Min,
    MinLength,
    Name,
    Pattern,
    Schema,
    Struct,
    Union,
    alias,
    field,
    library,
    namespace,
    schema,
):
    # `typing.get_overloads` finds overloads by module and qualified name: register them
    # again under the preserved module identity, in their order.
    for _overload in typing.get_overloads(_public):
        _overload.__module__ = __name__
        typing.overload(_overload)
    _public.__module__ = __name__
del _public, _overload
