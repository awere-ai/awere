"""Runtime support for generated schema bindings (spec S5 5.5.2 item 1).

Generated modules (see `awere_sdk._authoring.wire_generate`) define frozen dataclasses for the
structures and union variants of a schema, and one `Binding` that converts
between those instances and canonical JSON. The conversion follows the schema, so
the generated code stays small:

- a `list` is a `tuple`, a `set` a `frozenset`, a `map` a `dict`;
- an `object` is an `ObjectReference` or, for a component that runs under the SDK, the
  `sdk.Object` itself (any `ObjectLike`, see below);
- an enum is its string, and a union is the instance of its variant's class, which has
  the union's `by` member as a class attribute that holds the variant's name;
- a struct or union defined inline has a class too, named by its path (the type, the
  fields and `Item` for the elements of a collection, then the variant), for example
  `MessageUsage` for the struct of the field `usage` of `Message`;
- a `number` is an `int` or a `float`, each as the value is written.

Encoding validates the value it produces, and omits optional members that equal their
default. Decoding validates first, so unknown members are refused and defaults applied.
The constraints of a schema (`min`, `max`, `min_length`, `max_length`, `pattern`) are part of
validation: `to_value`, `encode`, `decode` and `from_value` check them, `build` (which takes
a value that `validate` returned) relies on that, and constructing an instance by hand
checks nothing until it is encoded.

Objects (S5 5.7.2). The SDK delivers and takes an `sdk.Object` at the positions where a
schema declares an object, and lists only those. `to_value` therefore passes an
`ObjectLike` held at an object position through unchanged (the validated check sees its
reference), so the value it returns can be sent as it is; `from_value` accepts a value
with `ObjectLike`s at those positions and puts the same object into the instance. An
`ObjectReference` stays what it was: the reference of a recorded value, which the SDK does not
list. `encode` and `decode` work on canonical JSON, which holds references only.
"""

from __future__ import annotations

import copy
import dataclasses
import keyword
from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar, Protocol, cast, runtime_checkable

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
    fields_of,
    locate,
)
from awere_sdk._lang.validate import validate_type
from awere_sdk.canonical import JsonValue, canonical_bytes, parse_json_bytes

_SHADOWING = frozenset(
    {"field", "frozenset", "dict", "tuple", "cast", "dataclass", "ClassVar", "Literal"}
)
"""Names that the generated class bodies use: a member of this name would hide them."""


def python_name(name: str) -> str:
    """The attribute name of a schema member: keywords, and the names that the generated
    code itself uses in a class body, get a trailing underscore."""
    return f"{name}_" if keyword.iskeyword(name) or name in _SHADOWING else name


class Generated(Protocol):
    """An instance of a generated class: a frozen dataclass for a named structure or a
    union variant, with `encode` and `decode` to canonical JSON."""

    _schema_key: ClassVar[str]

    def encode(self) -> bytes: ...


@dataclass(frozen=True)
class ObjectReference:
    """An object reference, the wire form of an `object` value (S5 5.10.1): the object's
    digest, its size in bytes and its media type."""

    digest: str
    size: int
    media_type: str


@runtime_checkable
class ObjectLike(Protocol):
    """What the bindings take for an object: an `awere_sdk.Object` is one.

    It has the bytes, their media type and their digest."""

    @property
    def digest(self) -> str: ...

    @property
    def media_type(self) -> str: ...

    @property
    def data(self) -> bytes: ...


def object_reference(item: ObjectLike) -> dict[str, JsonValue]:
    """The wire reference of an object: its digest, media type and size."""
    return {
        "digest": item.digest,
        "media_type": item.media_type,
        "size": len(item.data),
    }


def _references(
    value: object, found: dict[tuple[str, str, int], ObjectLike] | None = None
) -> object:
    """`value` with each `ObjectLike` replaced by its reference; the objects found are
    put into `found` by their reference."""
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, ObjectLike) and not isinstance(value, ObjectReference):
        reference = object_reference(value)
        if found is not None:
            found[(value.digest, value.media_type, len(value.data))] = value
        return reference
    if isinstance(value, dict):
        return {key: _references(member, found) for key, member in value.items()}
    if isinstance(value, (list, tuple)):
        return [_references(member, found) for member in value]
    return value


def same_value(left: object, right: object) -> bool:
    """Whether two values are the same S1 value: of the same type (so `1`, `1.0` and
    `True` differ) and equal; floats compare by their representation (`-0.0` is not
    `0.0`). Python's `==` would call all of these equal."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            same_value(member, right[key]) for key, member in left.items()
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            same_value(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, float) and isinstance(right, float):
        return repr(left) == repr(right)
    return left == right


class Binding:
    """Converts instances of generated classes to and from canonical JSON.

    `classes` maps the location of a struct in the schema document to its generated
    class: ``/types/Name`` for a named struct, ``/types/Name/variants/tag`` for a union
    variant, and the pointer of the type for a struct or union defined inline, for
    example ``/types/Name/fields/usage``, ``/types/Name/fields/parts/of`` or ``/root``.
    """

    def __init__(self, schema: Schema, classes: Mapping[str, type]) -> None:
        self.schema = schema
        self.classes = dict(classes)
        self._located: dict[str, tuple[SchemaType, str | None]] = {}

    def _at(self, location: str) -> tuple[SchemaType, str | None]:
        """`locate`, remembered: a message is built and encoded many times."""
        found = self._located.get(location)
        if found is None:
            found = self._located[location] = locate(self.schema, location)
        return found

    # Encoding ------------------------------------------------------------------

    def to_value(self, instance: Generated) -> dict[str, JsonValue]:
        """The portable value of a generated instance, validated, with its objects in place.

        An `ObjectLike` held at an object position stays in the value (see the module
        text); an `ObjectReference` becomes its reference."""
        return self._value(instance)[0]

    def encode(self, instance: Generated) -> bytes:
        """Canonical JSON bytes of a generated instance; an object is its reference."""
        return canonical_bytes(self._value(instance)[1])

    def _value(self, instance: Generated) -> tuple[dict[str, JsonValue], JsonValue]:
        """The value with its objects, and the value with their references."""
        expression, variant = self._at(instance._schema_key)
        value = cast(dict[str, JsonValue], self._members(expression, variant, instance))
        plain = cast(JsonValue, _references(value))
        validate_type(self.schema, expression, plain)
        return value, plain

    def _members(
        self, expression: SchemaType, variant: str | None, instance: object
    ) -> dict[str, object]:
        if isinstance(expression, UnionDef):
            assert variant is not None
            fields = fields_of(expression, variant)
            result: dict[str, object] = {expression.by: variant}
        else:
            assert isinstance(expression, StructDef)
            fields = dict(expression.fields)
            result = {}
        for field in fields.values():
            value = self._encode(field.type, getattr(instance, python_name(field.name)))
            if not field.optional or not same_value(value, field.default):
                result[field.name] = value
        return result

    def _encode(self, expression: SchemaType, value: object) -> object:
        if value is None:
            return None
        match expression:
            case Primitive() | EnumDef():
                return value
            case Named(name=name):
                return self._encode(self.schema.types[name], value)
            case StructDef():
                return self._members(expression, None, value)
            case UnionDef(by=by):
                return self._members(expression, getattr(value, python_name(by)), value)
            case ListOf(of=item):
                return [self._encode(item, element) for element in iterate(value)]
            case SetOf(of=item):
                elements = [self._encode(item, element) for element in iterate(value)]
                numbers = sorted(e for e in elements if isinstance(e, int))
                texts = sorted(e for e in elements if isinstance(e, str))
                return [*numbers, *texts]
            case MapOf(of=item):
                assert isinstance(value, Mapping)
                return {
                    key: self._encode(item, element) for key, element in value.items()
                }
            case ObjectDef():
                if isinstance(value, ObjectReference):
                    return dataclasses.asdict(value)
                if not isinstance(value, ObjectLike):
                    raise TypeError(
                        f"an object is an ObjectReference or an sdk.Object, not "
                        f"{type(value).__name__}"
                    )
                return value
        raise AssertionError(expression)

    # Decoding ------------------------------------------------------------------

    def decode[T](self, cls: type[T], data: bytes) -> T:
        """Decode canonical JSON (any valid encoding) into an instance of `cls`."""
        key: str = getattr(cls, "_schema_key")
        _, variant = self._at(key)
        suffix = "" if variant is None else f"/variants/{variant}"
        result = self.decode_type(key.removesuffix(suffix), data)
        if not isinstance(result, cls):
            raise ValueError(f"the message is not a {cls.__name__}")
        return result

    def decode_type(self, name: str, data: bytes) -> Generated:
        """Decode into the instance of a struct or union: a named type, or a location
        of the document (``/root``)."""
        return self.from_value(name, cast(JsonValue, parse_json_bytes(data)))

    def from_value(self, name: str, value: JsonValue) -> Generated:
        """Validate a decoded value and build the instance of a type.

        `name` is a named type, or a location of the document (``/root``). The value may
        hold `ObjectLike`s (an `sdk.Object`) at its object positions: they are checked by
        their reference and the instance holds them itself."""
        found: dict[tuple[str, str, int], ObjectLike] = {}
        plain = cast(JsonValue, _references(value, found))
        expression, _ = self._at(_location(name))
        role = None if name.startswith("/") else name
        validated = validate_type(self.schema, expression, plain, role)
        return self.build(name, validated, found)

    def build(
        self,
        name: str,
        validated: JsonValue,
        objects: Mapping[tuple[str, str, int], ObjectLike] | None = None,
    ) -> Generated:
        """Build the instance of a type from `validate`'s result (defaults applied); the
        value is not checked again. `objects` maps the (digest, media type, size) of a
        reference to the object to hold in its place."""
        location = _location(name)
        expression, _ = self._at(location)
        return cast(
            Generated, self._decode(expression, location, validated, objects or {})
        )

    def _decode(
        self,
        expression: SchemaType,
        location: str,
        value: object,
        objects: Mapping[tuple[str, str, int], ObjectLike],
    ) -> object:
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
                assert isinstance(value, dict)
                places = {key: f"{location}/fields/{key}" for key in fields}
                return self._build(
                    self.classes[location], fields, places, value, objects
                )
            case UnionDef(by=by):
                assert isinstance(value, dict)
                tag = value[by]
                variant = f"{location}/variants/{tag}"
                places = {key: f"{location}/common/{key}" for key in expression.common}
                places |= {
                    key: f"{variant}/fields/{key}"
                    for key in expression.variants[tag].fields
                }
                return self._build(
                    self.classes[variant],
                    fields_of(expression, tag),
                    places,
                    value,
                    objects,
                )
            case ListOf(of=item):
                return tuple(
                    self._decode(item, f"{location}/of", element, objects)
                    for element in iterate(value)
                )
            case SetOf(of=item):
                return frozenset(
                    self._decode(item, f"{location}/of", element, objects)
                    for element in iterate(value)
                )
            case MapOf(of=item):
                assert isinstance(value, dict)
                return {
                    key: self._decode(item, f"{location}/of", element, objects)
                    for key, element in value.items()
                }
            case ObjectDef():
                assert isinstance(value, dict)
                reference = ObjectReference(**value)
                held = objects.get(
                    (reference.digest, reference.media_type, reference.size)
                )
                return reference if held is None else held
        raise AssertionError(expression)

    def _build(
        self,
        cls: type,
        fields: Mapping[str, Field],
        places: Mapping[str, str],
        value: dict[str, object],
        objects: Mapping[tuple[str, str, int], ObjectLike],
    ) -> object:
        """The instance of `cls`; `places` gives the location of each field."""
        return cls(
            **{
                python_name(name): self._decode(
                    field.type,
                    places[name],
                    copy.deepcopy(value.get(name)),
                    objects,
                )
                for name, field in fields.items()
            }
        )


def _location(name: str) -> str:
    """The location of a type: a name stands for ``/types/NAME``."""
    return name if name.startswith("/") else f"/types/{name}"


def iterate(value: object) -> list[object]:
    """The elements of a tuple, list, set or frozenset, as a list."""
    assert isinstance(value, (list, tuple, set, frozenset))
    return list(value)
