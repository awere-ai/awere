"""Conversion between Python values and the JSON values of an exported document."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from awere_sdk._errors import SchemaError
from awere_sdk._lang.bindings import same_value
from awere_sdk._lang.model import (
    EnumDef,
    ListOf,
    MapOf,
    Named,
    ObjectDef,
    Primitive,
    SchemaType,
    SetOf,
    StructDef,
    UnionDef,
    locate,
)
from awere_sdk._lang.model import (
    Schema as Parsed,
)
from awere_sdk._lang.validate import ValidationError, validate_type
from awere_sdk._schemas.metadata import (
    FLOAT_EXACT,
    class_info,
    trusted,
    variant_info,
)
from awere_sdk._values import ABSENT, Object
from awere_sdk.canonical import JsonValue, canonical_bytes, parse_json_bytes


@dataclass
class Model:
    """A document exported from Python, loaded, with the class of each location."""

    document: dict[str, JsonValue]
    schema: Parsed
    classes: dict[str, type]
    label: str
    """What the document is, for messages."""
    codec: Codec = dataclasses.field(init=False)
    json_codec: JsonCodec = dataclasses.field(init=False)

    def __post_init__(self) -> None:
        self.codec = Codec(self)
        self.json_codec = JsonCodec(self)


def _any_type(schema: Parsed, expression: SchemaType) -> bool:
    """Whether a type expression of `schema` is `any`, directly or through names."""
    seen: set[str] = set()
    while isinstance(expression, Named) and expression.name not in seen:
        seen.add(expression.name)
        expression = schema.types[expression.name]
    return isinstance(expression, Primitive) and expression.name == "any"


class Codec:
    """Converts between Python values and JSON values through one exported document.

    A JSON value here may hold `Object`s at its object positions (the SDK lists them
    out of band, S5 5.7.2); `references` replaces them by their references."""

    def __init__(self, model: Model) -> None:
        self.model = model
        self.schema = model.schema
        self._located: dict[str, tuple[SchemaType, str | None]] = {}

    def at(self, location: str) -> SchemaType:
        found = self._located.get(location)
        if found is None:
            found = self._located[location] = locate(self.schema, location)
        return found[0]

    # Python -> JSON -----------------------------------------------------------------

    def to_value(self, value: object, location: str = "/root") -> JsonValue:
        """The JSON value of `value` (with its `Object`s), validated."""
        expression = self.at(location)
        result = self._encode(expression, location, value, "")
        try:
            validate_type(self.schema, expression, references(result))
        except ValidationError as error:
            raise SchemaError(
                f"the value does not conform to {self._what()} at"
                f" {error.pointer or '/'}: {error.reason}",
                error.pointer,
            ) from None
        return result

    def check(self, instance: object) -> None:
        self.to_value(instance)

    def _what(self) -> str:
        return self.model.label

    def _wrong(self, path: str, expected: str, value: object) -> SchemaError:
        return SchemaError(
            f"the value does not conform to {self._what()} at {path or '/'}: expected"
            f" {expected}, not {type(value).__name__}",
            path,
        )

    def _encode(
        self, expression: SchemaType, location: str, value: object, path: str
    ) -> Any:
        match expression:
            case Primitive(name="float"):
                if type(value) is int and abs(value) <= FLOAT_EXACT:
                    return float(value)
                return value
            case Primitive(name="any"):
                if value is ABSENT:
                    raise SchemaError(
                        f"the value does not conform to {self._what()} at"
                        f" {path or '/'}: sdk.ABSENT stands only for an optional"
                        " `any` field that is left out",
                        path,
                    )
                found = _object_in(value, path)
                if found is not None:
                    raise SchemaError(
                        f"the value does not conform to {self._what()} at {found}: an"
                        " sdk.Object stands only where the schema declares an object",
                        found,
                    )
                return value
            case Primitive() | EnumDef():
                return value
            case Named(name=name):
                return self._encode(
                    self.schema.types[name], f"/types/{name}", value, path
                )
            case StructDef(fields=fields):
                expected = self.model.classes.get(location)
                if expected is None or type(value) is not expected:
                    raise self._wrong(
                        path,
                        "a " + (expected.__name__ if expected else "struct"),
                        value,
                    )
                return self._members(fields, location, "fields", value, path, {})
            case UnionDef(by=by):
                info = variant_info(value)
                tag = None if info is None else info.tag
                expected = (
                    None
                    if tag is None
                    else self.model.classes.get(f"{location}/variants/{tag}")
                )
                if expected is None or type(value) is not expected:
                    names = sorted(
                        cls.__name__
                        for key, cls in self.model.classes.items()
                        if key.startswith(f"{location}/variants/")
                        and key.count("/") == location.count("/") + 2
                    )
                    raise self._wrong(path, "one of " + ", ".join(names), value)
                assert tag is not None
                result = self._members(
                    expression.common, location, "common", value, path, {by: tag}
                )
                return self._members(
                    expression.variants[tag].fields,
                    f"{location}/variants/{tag}",
                    "fields",
                    value,
                    path,
                    result,
                )
            case ListOf(of=item):
                if not isinstance(value, (list, tuple)):
                    raise self._wrong(path, "a list", value)
                return [
                    self._encode(item, f"{location}/of", element, f"{path}/{index}")
                    for index, element in enumerate(value)
                ]
            case SetOf(of=item):
                if not isinstance(value, (set, frozenset)):
                    raise self._wrong(path, "a frozenset", value)
                elements = [
                    self._encode(item, f"{location}/of", element, f"{path}/{index}")
                    for index, element in enumerate(value)
                ]
                return sorted(elements, key=lambda e: (isinstance(e, str), e))
            case MapOf(of=item):
                if not isinstance(value, Mapping):
                    raise self._wrong(path, "a dict", value)
                result_map: dict[str, Any] = {}
                for key, element in value.items():
                    if not isinstance(key, str):
                        raise SchemaError(
                            f"the value does not conform to {self._what()} at"
                            f" {path or '/'}: the key {key!r} is not text",
                            path,
                        )
                    result_map[key] = self._encode(
                        item, f"{location}/of", element, f"{path}/{_token(key)}"
                    )
                return result_map
            case ObjectDef():
                if not isinstance(value, Object):
                    raise self._wrong(path, "an sdk.Object", value)
                return value
        raise AssertionError(expression)

    def _members(
        self,
        fields: Mapping[str, Any],
        location: str,
        member: str,
        value: object,
        path: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        info = class_info(type(value))
        for name, item in fields.items():
            member_value = getattr(value, info.attr_of[name])
            here = f"{path}/{_token(name)}"
            any_field = _any_type(self.schema, item.type)
            if member_value is ABSENT:
                if any_field and item.optional and item.default is None:
                    continue
                raise SchemaError(
                    f"the value does not conform to {self._what()} at {here}:"
                    + (
                        " the field is required"
                        if any_field and not item.optional
                        else " sdk.ABSENT stands only for an optional `any` field"
                        " without a default"
                    ),
                    here,
                )
            if member_value is None and not any_field:
                if item.optional:
                    continue
                raise SchemaError(
                    f"the value does not conform to {self._what()} at {here}:"
                    " the field is required",
                    here,
                )
            encoded = self._encode(
                item.type, f"{location}/{member}/{name}", member_value, here
            )
            if (
                item.optional
                and item.default is not None
                and same_value(encoded, item.default)
            ):
                continue
            result[name] = encoded
        return result

    # JSON -> Python -----------------------------------------------------------------

    def from_value(self, value: object, location: str = "/root") -> Any:
        """The Python value of a JSON value (with its `Object`s), validated, with the
        defaults applied."""
        found: dict[tuple[str, str, int], Object] = {}
        plain = references(value, found)
        expression = self.at(location)
        try:
            validated = validate_type(self.schema, expression, plain)
        except ValidationError as error:
            raise SchemaError(
                f"the value does not conform to {self._what()} at"
                f" {error.pointer or '/'}: {error.reason}",
                error.pointer,
            ) from None
        trusted.depth = getattr(trusted, "depth", 0) + 1
        try:
            return self._decode(expression, location, validated, found)
        finally:
            trusted.depth -= 1

    def _decode(
        self,
        expression: SchemaType,
        location: str,
        value: Any,
        objects: Mapping[tuple[str, str, int], Object],
    ) -> Any:
        if value is None:
            return None
        match expression:
            case Primitive() | EnumDef():
                return value
            case Named(name=name):
                return self._decode(
                    self.schema.types[name], f"/types/{name}", value, objects
                )
            case StructDef(fields=fields):
                cls = self.model.classes[location]
                return self._build(cls, fields, location, "fields", value, objects, {})
            case UnionDef(by=by):
                tag = value[by]
                place = f"{location}/variants/{tag}"
                cls = self.model.classes[place]
                built = self._kwargs(
                    cls, expression.common, location, "common", value, objects
                )
                return self._build(
                    cls,
                    expression.variants[tag].fields,
                    place,
                    "fields",
                    value,
                    objects,
                    built,
                )
            case ListOf(of=item):
                return [
                    self._decode(item, f"{location}/of", element, objects)
                    for element in value
                ]
            case SetOf(of=item):
                return frozenset(
                    self._decode(item, f"{location}/of", element, objects)
                    for element in value
                )
            case MapOf(of=item):
                return {
                    key: self._decode(item, f"{location}/of", element, objects)
                    for key, element in value.items()
                }
            case ObjectDef():
                key = (value["digest"], value["media_type"], value["size"])
                held = objects.get(key)
                if held is None:
                    raise SchemaError(
                        "the value holds an object reference whose bytes are not here;"
                        " objects reach a component through its ports"
                    )
                return held
        raise AssertionError(expression)

    def _kwargs(
        self,
        cls: type,
        fields: Mapping[str, Any],
        location: str,
        member: str,
        value: Mapping[str, Any],
        objects: Mapping[tuple[str, str, int], Object],
    ) -> dict[str, Any]:
        info = class_info(cls)
        return {
            info.attr_of[name]: (
                self._decode(
                    item.type, f"{location}/{member}/{name}", value[name], objects
                )
                if name in value
                else ABSENT
                if _any_type(self.schema, item.type)
                else None
            )
            for name, item in fields.items()
        }

    def _build(
        self,
        cls: type,
        fields: Mapping[str, Any],
        location: str,
        member: str,
        value: Mapping[str, Any],
        objects: Mapping[tuple[str, str, int], Object],
        built: dict[str, Any],
    ) -> Any:
        built.update(self._kwargs(cls, fields, location, member, value, objects))
        return cls(**built)


def has_objects(document: Mapping[str, JsonValue]) -> bool:
    """Whether a schema document has an `object` position reachable from its root."""
    types = cast(Mapping[str, JsonValue], document.get("types", {}))
    seen: set[str] = set()

    def fields(group: JsonValue) -> bool:
        return isinstance(group, dict) and any(walk(item) for item in group.values())

    def walk(node: JsonValue) -> bool:
        if not isinstance(node, dict):
            return False
        kind = node.get("type")
        if kind == "object":
            return True
        if kind in ("list", "set", "map"):
            return walk(node.get("of"))
        if kind == "struct":
            return fields(node.get("fields"))
        if kind == "union":
            variants = node.get("variants")
            return fields(node.get("common")) or (
                isinstance(variants, dict)
                and any(
                    isinstance(item, dict) and fields(item.get("fields"))
                    for item in variants.values()
                )
            )
        if isinstance(kind, str) and kind in types and kind not in seen:
            seen.add(kind)
            return walk(types[kind])
        return False

    return walk(document.get("root"))


def no_objects(model: Model, what: str) -> None:
    """Refuse a schema with an `object` position: it has no JSON form."""
    if has_objects(model.document):
        raise SchemaError(
            f"the schema {what} has an object position, so it has no JSON form; use"
            " the schema class"
        )


def _plain(value: object, path: str) -> JsonValue:
    """`value` as fresh plain JSON containers; anything else is not a JSON value."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        found: dict[str, JsonValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise SchemaError(
                    f"a JSON value has text keys: {key!r} at {path or '/'}", path
                )
            found[key] = _plain(item, f"{path}/{_token(key)}")
        return found
    if isinstance(value, (list, tuple)):
        return [_plain(item, f"{path}/{index}") for index, item in enumerate(value)]
    raise SchemaError(
        f"{type(value).__name__} at {path or '/'} is not a JSON value: use null,"
        " booleans, numbers, text, lists and maps",
        path,
    )


def normalized(value: object) -> JsonValue:
    """The canonical form of a JSON value, as fresh containers."""
    try:
        return cast(JsonValue, parse_json_bytes(canonical_bytes(value)))
    except (TypeError, ValueError) as error:
        raise SchemaError(f"the value is not a portable JSON value ({error})") from None


def fresh(value: JsonValue) -> JsonValue:
    return normalized(references(value))


class JsonCodec(Codec):
    """The JSON form of a schema's values: a value is a JSON value, validated against
    the schema as it is (no defaults are applied, no sorting) and handed on as given.
    It is the codec of a `json=True` port and of a `sdk.JsonValue` configuration."""

    def to_value(self, value: object, location: str = "/root") -> JsonValue:
        """`value`, validated, as fresh JSON containers."""
        return self._checked(value, location)

    def from_value(self, value: object, location: str = "/root") -> Any:
        """`value`, validated, as fresh JSON containers."""
        return self._checked(value, location)

    def _checked(self, value: object, location: str) -> JsonValue:
        no_objects(self.model, self._what())
        plain = _plain(value, "")
        expression = self.at(location)
        try:
            validate_type(self.schema, expression, plain)
        except ValidationError as error:
            raise SchemaError(
                f"the value does not conform to {self._what()} at"
                f" {error.pointer or '/'}: {error.reason}",
                error.pointer,
            ) from None
        return plain


def _object_in(value: object, path: str) -> str | None:
    """The pointer of an `Object` inside a value of an `any` position, or None."""
    if isinstance(value, Object):
        return path or "/"
    if isinstance(value, Mapping):
        for key, item in value.items():
            found = _object_in(item, f"{path}/{_token(str(key))}")
            if found is not None:
                return found
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found = _object_in(item, f"{path}/{index}")
            if found is not None:
                return found
    return None


def _token(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def references(
    value: object, found: dict[tuple[str, str, int], Object] | None = None
) -> JsonValue:
    """`value` with each `Object` replaced by its reference `{digest, size,
    media_type}`; `found` collects the objects by their reference."""
    if isinstance(value, Object):
        key = (value.digest, value.media_type, len(value.data))
        if found is not None:
            found[key] = value
        return {"digest": key[0], "media_type": key[1], "size": key[2]}
    if isinstance(value, dict):
        return {k: references(v, found) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [references(v, found) for v in value]
    return cast(JsonValue, value)
