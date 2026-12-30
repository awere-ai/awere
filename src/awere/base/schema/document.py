"""Schema documents: loading, checking and identity (spec S3 3.2, S5 5.5.2).

A schema document is a portable JSON value; `spec/schema/README.md` describes the
format (`awere.schema`, the only language that is read). `schema_from_value` checks a decoded
document completely and returns a `Schema` that the validator and the binding generator
use. The document is content-addressed: `schema_digest` is the SHA-256 of its canonical
`awere-json-1` encoding (S1 1.7).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import cast

from awere.base.canonical import (
    INTEGER_MAX,
    INTEGER_MIN,
    JsonValue,
    canonical_bytes,
    parse_json_bytes,
    sha256_text,
)
from awere.base.schema.iregexp import IRegexpError, compile_iregexp
from awere.base.schema.model import (
    BASE_TYPES,
    CONSTRUCTORS,
    FIELD_NAME,
    MEDIA_TYPE,
    TYPE_NAME,
    Constraints,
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
    parse_version,
)
from awere.base.schema.validate import ValidationError, validate_default
from awere.base.versions import check_version

SCHEMA_FORMAT = "awere.schema"
"""The `format` member of a document: the schema language that is read."""
SCHEMA_FORMAT_VERSION = 1
"""The supported `format_version` of the `awere.schema` language."""
_CONSTRAINT_KEYS = ("min", "max", "min_length", "max_length", "pattern")
_BASE_CONSTRAINTS = {
    "bool": (),
    "any": (),
    "int": ("min", "max"),
    "float": ("min", "max"),
    "number": ("min", "max"),
    "string": ("min_length", "max_length", "pattern"),
}
_LENGTHS = ("min_length", "max_length")
_BINDING_NAMES = frozenset({"encode", "decode"})
_SCHEMA_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", re.ASCII)
_ORDERED = frozenset({"int", "string"})


class SchemaDocumentError(ValueError):
    """A schema document breaks the format; `pointer` locates the problem, and `fix`,
    when it is not None, says what to do about it."""

    def __init__(self, pointer: str, reason: str, fix: str | None = None) -> None:
        super().__init__(f"{pointer or '/'}: {reason}")
        self.pointer = pointer
        self.reason = reason
        self.fix = fix


def schema_digest(document: JsonValue) -> str:
    """The content address of a schema document: SHA-256 of its canonical JSON."""
    return sha256_text(canonical_bytes(document))


def _member_error(pointer: str, reason: str, allowed: set[str]) -> SchemaDocumentError:
    accepted = "Accepted members: " + (", ".join(sorted(allowed)) or "none")
    return SchemaDocumentError(
        pointer,
        f"{reason}. {accepted}",
        "correct the member named by the pointer. " + accepted,
    )


def _members(
    value: object, path: str, required: set[str], optional: set[str]
) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SchemaDocumentError(path, "expected an object")
    for key in value:
        if key not in required | optional:
            raise _member_error(f"{path}/{key}", "unknown member", required | optional)
    for key in sorted(required - set(value)):
        raise SchemaDocumentError(f"{path}/{key}", "missing member")
    return value


def _text(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise SchemaDocumentError(path, "expected a string")
    return value


def _meaningless(path: str, spelling: str, why: str) -> SchemaDocumentError:
    """A member whose value says what leaving it out says."""
    return SchemaDocumentError(path, f"{spelling} {why}: omit it", "omit it")


def _description(container: Mapping[str, object], path: str) -> str:
    """The optional `description` of `container`; an empty one is refused."""
    if "description" not in container:
        return ""
    text = _text(container["description"], f"{path}/description")
    if not text:
        raise _meaningless(
            f"{path}/description", '"description": ""', "describes nothing"
        )
    return text


def schema_from_value(document: JsonValue) -> Schema:
    """Check a decoded schema document and return it parsed.

    Raises `SchemaDocumentError` for any breach of the format, including unresolved
    names and defaults that do not conform to their type.
    """
    if not isinstance(document, dict):
        raise SchemaDocumentError("", "expected an object")
    given = document.get("format")
    check_version(
        document,
        SCHEMA_FORMAT,
        lambda message: SchemaDocumentError(
            "/format" if given != SCHEMA_FORMAT else "/format_version",
            message,
        ),
        member="format_version",
    )
    top = _members(
        document,
        "",
        {"format", "format_version", "id", "version", "types"},
        {"root", "description"},
    )
    schema_id = _text(top["id"], "/id")
    if _SCHEMA_ID.fullmatch(schema_id) is None:
        raise SchemaDocumentError("/id", "not a schema id")
    try:
        version = parse_version(_text(top["version"], "/version"))
    except ValueError as error:
        raise SchemaDocumentError("/version", str(error)) from None
    _description(top, "")
    raw_types = top["types"]
    if not isinstance(raw_types, dict):
        raise SchemaDocumentError("/types", "expected an object")
    types: dict[str, SchemaType] = {}
    for name, body in raw_types.items():
        path = f"/types/{name}"
        if TYPE_NAME.fullmatch(name) is None:
            raise SchemaDocumentError(path, "type names are CamelCase identifiers")
        definition = _type(body, path)
        if isinstance(definition, Named):
            raise SchemaDocumentError(
                f"{path}/type",
                "a definition is not a reference to another type: write the"
                " definition here, or use the other type directly",
            )
        types[name] = definition
    root = _type(top["root"], "/root") if "root" in top else None
    schema = Schema(schema_id, version, root, types, document, schema_digest(document))
    _check_references(schema)
    _check_defaults(schema)
    return schema


def parse_schema(data: bytes) -> Schema:
    """Decode the JSON text of a schema document and check it, as `schema_from_value` does.

    Raises `ValueError` if `data` is not strict UTF-8 JSON of the portable profile (S1)
    and `SchemaDocumentError` for a breach of the schema format.
    """
    return schema_from_value(cast(JsonValue, parse_json_bytes(data)))


def read_schema(path: Path | str) -> Schema:
    """Read the schema document in a file and check it, as `parse_schema` does.

    Also raises `OSError` if the file cannot be read.
    """
    return parse_schema(Path(path).read_bytes())


# Types -----------------------------------------------------------------------------------


def _type(value: object, path: str, *, field: bool = False) -> SchemaType:
    """A type object: a base type, a name, or an inline definition.

    A field also takes `optional` and `default`, which `_fields` reads.
    """
    if not isinstance(value, dict):
        raise SchemaDocumentError(path, "expected an object")
    if "type" not in value:
        raise SchemaDocumentError(f"{path}/type", "missing member")
    kind = value["type"]
    if not isinstance(kind, str):
        raise SchemaDocumentError(f"{path}/type", "expected a string")
    required: set[str] = set()
    optional = {"type", "description"}
    if kind in BASE_TYPES:
        optional.update(_BASE_CONSTRAINTS[kind])
    elif kind in CONSTRUCTORS:
        required, optional = _constructor_members(kind, optional)
    elif TYPE_NAME.fullmatch(kind) is None:
        raise SchemaDocumentError(f"{path}/type", _not_a_type(kind))
    if field:
        optional |= {"optional", "default"}
    for key in value:
        if key not in required and key not in optional:
            raise _member_error(
                f"{path}/{key}", _unknown(key, kind), required | optional
            )
    for key in sorted(required - set(value)):
        raise SchemaDocumentError(f"{path}/{key}", "missing member")
    description = _description(value, path)
    if kind in BASE_TYPES:
        return Primitive(kind, _constraints(value, kind, path), description)
    if kind == "struct":
        return StructDef(_fields(value["fields"], f"{path}/fields", ()), description)
    if kind == "enum":
        return EnumDef(_enum_values(value["values"], f"{path}/values"), description)
    if kind == "union":
        return _union(value, path, description)
    if kind in ("list", "set", "map"):
        element = _type(value["of"], f"{path}/of")
        constraints = _constraints(value, kind, path)
        build = {"list": ListOf, "set": SetOf, "map": MapOf}[kind]
        return build(element, constraints, description)
    if kind == "object":
        media_types = _media_types(value["media_types"], f"{path}/media_types")
        return ObjectDef(media_types, description)
    return Named(kind, description)


def _not_a_type(kind: str) -> str:
    return (
        f"{kind!r} is not a base type ({', '.join(sorted(BASE_TYPES))}), a constructor"
        f" ({', '.join(sorted(CONSTRUCTORS))}) or a CamelCase type name"
    )


def _constructor_members(kind: str, optional: set[str]) -> tuple[set[str], set[str]]:
    match kind:
        case "struct":
            return {"fields"}, optional
        case "enum":
            return {"values"}, optional
        case "union":
            return {"by", "variants"}, optional | {"common"}
        case "object":
            return {"media_types"}, optional
    return {"of"}, optional | set(_LENGTHS)


def _unknown(key: str, kind: str) -> str:
    """Why a member is not allowed on a type object of this `kind`."""
    if key in ("optional", "default"):
        return f"only a field takes {key!r}"
    if key in ("min", "max"):
        reason = "applies to int, float and number only"
    elif key in _LENGTHS:
        reason = "applies to string, list, set and map only"
    elif key == "pattern":
        reason = "applies to string only"
    else:
        return "unknown member"
    if TYPE_NAME.fullmatch(kind) is not None:
        reason += "; a reference to a named type takes no constraint: put it on the definition"
    return reason


def _enum_values(values: object, path: str) -> tuple[str, ...]:
    if (
        not isinstance(values, list)
        or not values
        or not all(isinstance(item, str) and item for item in values)
        or values != sorted(set(values))
    ):
        raise SchemaDocumentError(path, "expected sorted, distinct, nonempty strings")
    return tuple(values)


def _media_types(value: object, path: str) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or not all(
            isinstance(item, str) and MEDIA_TYPE.fullmatch(item) for item in value
        )
        or value != sorted(set(value))
    ):
        raise SchemaDocumentError(
            path, "expected sorted, distinct type/subtype media types, at least one"
        )
    return tuple(value)


def _union(value: dict[str, object], path: str, description: str) -> UnionDef:
    by = value["by"]
    if (
        not isinstance(by, str)
        or FIELD_NAME.fullmatch(by) is None
        or by in _BINDING_NAMES
    ):
        raise SchemaDocumentError(f"{path}/by", "by names a snake_case member")
    reserved = (by,)
    if value.get("common") == {}:
        raise _meaningless(f"{path}/common", '"common": {}', "adds no field")
    common = _fields(value.get("common", {}), f"{path}/common", reserved)
    variants = value["variants"]
    if not isinstance(variants, dict) or not variants:
        raise SchemaDocumentError(f"{path}/variants", "expected variants")
    parsed: dict[str, StructDef] = {}
    for name, variant in variants.items():
        vpath = f"{path}/variants/{name}"
        if FIELD_NAME.fullmatch(name) is None:
            raise SchemaDocumentError(vpath, "variant names are snake_case")
        member = _members(variant, vpath, {"fields"}, {"description"})
        fields = _fields(member["fields"], f"{vpath}/fields", reserved)
        for clash in sorted(set(fields) & set(common)):
            raise SchemaDocumentError(
                f"{vpath}/fields/{clash}", "repeats a common field"
            )
        parsed[name] = StructDef(fields, _description(member, vpath))
    return UnionDef(by, common, parsed, description)


def _fields(value: object, path: str, reserved: tuple[str, ...]) -> dict[str, Field]:
    if not isinstance(value, dict):
        raise SchemaDocumentError(path, "expected an object")
    fields: dict[str, Field] = {}
    for name, spec in value.items():
        fpath = f"{path}/{name}"
        if FIELD_NAME.fullmatch(name) is None:
            raise SchemaDocumentError(fpath, "field names are snake_case")
        if name in reserved:
            raise SchemaDocumentError(fpath, f"{name!r} is reserved here")
        expression = _type(spec, fpath, field=True)
        assert isinstance(spec, dict)
        optional = spec.get("optional", False)
        if not isinstance(optional, bool):
            raise SchemaDocumentError(f"{fpath}/optional", "expected a boolean")
        if spec.get("optional") is False:
            raise _meaningless(
                f"{fpath}/optional",
                '"optional": false',
                "is what a field is unless it says otherwise",
            )
        if "default" in spec and spec["default"] is None:
            raise _meaningless(f"{fpath}/default", '"default": null', "is no default")
        default = spec.get("default")
        if default is not None and not optional:
            raise SchemaDocumentError(
                f"{fpath}/default", "only optional fields default"
            )
        fields[name] = Field(name, expression, optional, cast(JsonValue, default))
    return fields


def _constraints(member: dict[str, object], kind: str, path: str) -> Constraints | None:
    """The constraints of a type object (already known to apply to `kind`)."""
    given = {key: member[key] for key in _CONSTRAINT_KEYS if key in member}
    if not given:
        return None
    for key in ("min", "max"):
        if key in given:
            _check_bound(given[key], kind, f"{path}/{key}")
    for key in _LENGTHS:
        if key in given:
            length = given[key]
            if type(length) is not int or not 0 <= length <= INTEGER_MAX:
                raise SchemaDocumentError(f"{path}/{key}", "expected an integer from 0")
    if "pattern" in given:
        pattern = given["pattern"]
        if not isinstance(pattern, str):
            raise SchemaDocumentError(f"{path}/pattern", "expected a string")
        try:
            compile_iregexp(pattern)
        except IRegexpError as error:
            raise SchemaDocumentError(
                f"{path}/pattern", f"not an I-Regexp (RFC 9485): {error}"
            ) from None
    for low, high in (("min", "max"), ("min_length", "max_length")):
        if (
            low in given
            and high in given
            and cast(float, given[low]) > cast(float, given[high])
        ):
            raise SchemaDocumentError(f"{path}/{high}", f"is below {low}")
    return Constraints(
        min=cast("int | float | None", given.get("min")),
        max=cast("int | float | None", given.get("max")),
        min_length=cast("int | None", given.get("min_length")),
        max_length=cast("int | None", given.get("max_length")),
        pattern=cast("str | None", given.get("pattern")),
    )


def _check_bound(bound: object, kind: str, path: str) -> None:
    """A `min` or `max`: a number written in the literal form of the type."""
    if kind == "int":
        if type(bound) is not int or not INTEGER_MIN <= bound <= INTEGER_MAX:
            raise SchemaDocumentError(
                path, f"expected an integer in {INTEGER_MIN} ... {INTEGER_MAX}"
            )
    elif kind == "float":
        if type(bound) is not float or not math.isfinite(bound):
            raise SchemaDocumentError(
                path, "expected a finite float (written with . or e)"
            )
    elif type(bound) is int:
        if not INTEGER_MIN <= bound <= INTEGER_MAX:
            raise SchemaDocumentError(path, "integer outside -2^63 ... 2^64-1")
    elif type(bound) is not float or not math.isfinite(bound):
        raise SchemaDocumentError(path, "expected an integer or a finite float")


# References and defaults -----------------------------------------------------------------


def _children(
    expression: SchemaType, path: str
) -> Iterator[tuple[SchemaType, str, Field | None]]:
    """The types directly inside a type, with their paths (fields come with theirs)."""
    if isinstance(expression, StructDef):
        for key, member in expression.fields.items():
            yield member.type, f"{path}/fields/{key}", member
    elif isinstance(expression, UnionDef):
        for key, member in expression.common.items():
            yield member.type, f"{path}/common/{key}", member
        for tag, variant in expression.variants.items():
            for key, member in variant.fields.items():
                yield member.type, f"{path}/variants/{tag}/fields/{key}", member
    elif isinstance(expression, (ListOf, SetOf, MapOf)):
        yield expression.of, f"{path}/of", None


def _walk(
    expression: SchemaType, path: str, field: Field | None = None
) -> Iterator[tuple[SchemaType, str, Field | None]]:
    yield expression, path, field
    for child, child_path, child_field in _children(expression, path):
        yield from _walk(child, child_path, child_field)


def _all_types(schema: Schema) -> Iterator[tuple[SchemaType, str, Field | None]]:
    for name, definition in schema.types.items():
        yield from _walk(definition, f"/types/{name}")
    if schema.root is not None:
        yield from _walk(schema.root, "/root")


def _check_references(schema: Schema) -> None:
    for expression, path, _ in _all_types(schema):
        if isinstance(expression, Named) and expression.name not in schema.types:
            raise SchemaDocumentError(
                f"{path}/type", f"unknown type {expression.name!r}"
            )
        if isinstance(expression, SetOf) and not _ordered(schema, expression.of):
            raise SchemaDocumentError(
                f"{path}/of",
                "set elements are ints, strings or enums, or a named"
                " definition of an int, a string or an enum",
            )


def _ordered(schema: Schema, element: SchemaType) -> bool:
    if isinstance(element, Named):
        if element.name not in schema.types:
            return True  # reported as an unknown type, at the element
        element = schema.types[element.name]
    if isinstance(element, Primitive):
        return element.name in _ORDERED
    return isinstance(element, EnumDef)


def _check_defaults(schema: Schema) -> None:
    for _, path, field in _all_types(schema):
        if field is None or field.default is None:
            continue
        _check_default_shape(schema, field, f"{path}/default")
        try:
            validate_default(schema, field)
        except ValidationError as error:
            raise SchemaDocumentError(f"{path}/default", str(error)) from None


def _check_default_shape(schema: Schema, field: Field, path: str) -> None:
    expression = field.type
    if isinstance(expression, Named):
        expression = schema.types[expression.name]
    if isinstance(expression, (ListOf, SetOf, MapOf)):
        if field.default not in ([], {}):
            raise SchemaDocumentError(path, "collection defaults are empty")
        return
    if isinstance(expression, (StructDef, UnionDef, ObjectDef)):
        raise SchemaDocumentError(
            path, "structure, union and object fields default to absent only"
        )
