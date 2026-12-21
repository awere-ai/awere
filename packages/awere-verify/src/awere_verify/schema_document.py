"""Check the S3 schema documents carried as experiment dependencies."""

import re

from . import iregexp, records
from .wire import (
    SCALARS,
    SCHEMA_VERSION,
    Invalid,
    form_check,
    matches,
    ordered,
    require,
    value_bounds,
)

# Schema IDs start with an ASCII letter or digit.
SCHEMA_ID = r"[A-Za-z0-9][A-Za-z0-9_.:-]*"
SCHEMA_PATH = rf"schemas/({SCHEMA_ID})/({SCHEMA_VERSION})\.json"

FIELD = r"[a-z][a-z0-9_]*"
MEDIA = r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*"
NUMERIC = {"min", "max"}
LENGTHS = {"min_length", "max_length"}
COLLECTIONS = {"map", "list", "set"}
CONSTRUCTORS = {
    "struct": {"fields"},
    "enum": {"values"},
    "object": {"media_types"},
    "union": {"by", "variants"},
    **dict.fromkeys(COLLECTIONS, {"of"}),
}


def _members(doc, path, required, optional=()):
    require(type(doc) is dict, f"{path}: expected an object")
    missing = required - doc.keys()
    require(not missing, f"{path}/{min(missing, default='')}: missing member")
    extra = doc.keys() - required - set(optional) - {"description"}
    require(not extra, f"{path}/{min(extra, default='')}: unknown member")
    if "description" in doc:
        require(
            type(doc["description"]) is str and doc["description"],
            f"{path}/description: expected nonempty text",
        )


def _bounds(node, kind, path):
    for bound in NUMERIC & node.keys():
        require(type(node[bound]) in SCALARS[kind], f"{path}/{bound}: invalid bound")
    for bound in LENGTHS & node.keys():
        form_check(records.NAT, node[bound], f"{path}/{bound}: invalid length")
    for low, high in (("min", "max"), ("min_length", "max_length")):
        if low in node and high in node:
            require(node[low] <= node[high], f"{path}/{high}: below {low}")


def _default(value, node, path, patterns):
    kind = node["type"]
    if kind == "any":
        return
    if kind in COLLECTIONS:
        valid = value == ({} if kind == "map" else [])
    elif kind == "enum":
        valid = type(value) is str and value in node["values"]
    else:
        valid = kind in SCALARS and type(value) in SCALARS[kind]
    require(valid, f"{path}: invalid default")
    value_bounds(node, value, path)
    if "pattern" in node:
        require(
            iregexp.fullmatch(patterns[id(node)], value),
            f"{path}: does not match pattern",
        )


def check_carried_schema(doc, path):
    """Check a carried schema and the identity declared by its member path."""
    identity = re.fullmatch(SCHEMA_PATH, path)
    require(
        identity
        and type(doc) is dict
        and doc.get("format") == "awere.schema"
        and type(doc.get("format_version")) is int
        and doc["format_version"] == 1
        and identity.groups() == (doc.get("id"), doc.get("version")),
        f"{path}: path and schema identity differ",
    )
    check_schema_document(doc, path)


def check_schema_document(doc, path):
    """Check declared definitions, their references, and the root's type expression."""
    _members(
        doc, path, {"format", "format_version", "id", "version", "types"}, {"root"}
    )
    types = doc["types"]
    require(type(types) is dict, f"{path}/types: expected an object")
    for name, node in types.items():
        where = f"{path}/types/{name}"
        require(matches(r"[A-Z][A-Za-z0-9]*", name), f"{where}: invalid type name")
        require(
            type(node) is dict
            and type(node.get("type")) is str
            and node["type"] in SCALARS.keys() | CONSTRUCTORS.keys(),
            f"{where}/type: expected a definition",
        )

    def fields(mapping, where, reserved=()):
        require(type(mapping) is dict, f"{where}: expected fields")
        for name, field in mapping.items():
            label = f"{where}/{name}"
            require(
                matches(FIELD, name) and name not in reserved,
                f"{label}: invalid field name",
            )
            expression(field, label, field=True)

    def expression(node, where, *, field=False):
        require(type(node) is dict, f"{where}: expected a type object")
        kind = node.get("type")
        require(
            type(kind) is str
            and kind in SCALARS.keys() | CONSTRUCTORS.keys() | types.keys(),
            f"{where}/type: invalid type name or reference",
        )
        optional = {"optional", "default"} if field else set()
        if kind in ("int", "float", "number"):
            optional |= NUMERIC
        if kind in COLLECTIONS or kind == "string":
            optional |= LENGTHS
        if kind == "string":
            optional.add("pattern")
        if kind == "union":
            optional.add("common")
        _members(node, where, {"type"} | CONSTRUCTORS.get(kind, set()), optional)
        _bounds(node, kind, where)
        require(node.get("optional", True) is True, f"{where}/optional: expected true")
        if "pattern" in node:
            try:
                patterns[id(node)] = iregexp.parse(node["pattern"])
            except ValueError as error:
                raise Invalid(f"{where}/pattern: invalid I-Regexp: {error}") from None
        if "default" in node:
            require(
                node.get("optional") is True and node["default"] is not None,
                f"{where}/default: expected an optional value",
            )
            defaults.append(
                (node["default"], types.get(kind, node), f"{where}/default")
            )
        if kind in COLLECTIONS:
            element = node["of"]
            expression(element, f"{where}/of")
            if kind == "set":
                require(
                    types.get(element["type"], element)["type"]
                    in ("int", "string", "enum"),
                    f"{where}/of: unordered set element",
                )
        elif kind == "struct":
            fields(node["fields"], f"{where}/fields")
        elif kind == "union":
            tag, variants = node["by"], node["variants"]
            require(
                matches(FIELD, tag) and tag not in ("encode", "decode"),
                f"{where}/by: invalid tag",
            )
            common = node.get("common", {})
            if "common" in node:
                require(common != {}, f"{where}/common: empty common fields")
                fields(common, f"{where}/common", (tag,))
            require(
                type(variants) is dict and variants,
                f"{where}/variants: expected variants",
            )
            for name, variant in variants.items():
                label = f"{where}/variants/{name}"
                require(matches(FIELD, name), f"{label}: invalid variant name")
                _members(variant, label, {"fields"})
                fields(variant["fields"], f"{label}/fields", {tag, *common})
        elif kind in ("enum", "object"):
            label = f"{where}/{'values' if kind == 'enum' else 'media_types'}"
            values = node["values" if kind == "enum" else "media_types"]
            require(
                type(values) is list
                and values
                and all(type(value) is str and value for value in values),
                f"{label}: expected nonempty strings",
            )
            ordered(values, label)
            require(
                kind == "enum" or all(matches(MEDIA, value) for value in values),
                f"{label}: invalid media type",
            )

    defaults, patterns = [], {}
    try:
        for name, node in types.items():
            expression(node, f"{path}/types/{name}")
        if "root" in doc:
            expression(doc["root"], f"{path}/root")
        for value, node, where in defaults:
            _default(value, node, where, patterns)
    except RecursionError:
        raise Invalid(f"{path}: schema nesting exceeds the verifier limit") from None
