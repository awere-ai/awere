"""Validate S1 portable values against a schema and apply defaults (S5 5.5.2).

The input is a value as the canonical JSON decoder returns it (`parse_json_bytes`):
`None`, `bool`, `int`, `float`, `str`, `list` and `dict` with string keys. Integers and
floats are told apart by their Python type, which the decoder takes from the literal
form. The result is a new value in which a receiver has applied the defaults (5.5.2
item 4): an omitted optional field with a default is present with it, and one without a
default stays absent, not `None`. Unknown fields, enum values and union variants are
refused (item 5).
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Mapping
from typing import cast

from awere.base.canonical import INTEGER_MAX, INTEGER_MIN, JsonValue, has_surrogate
from awere.base.schema.iregexp import compile_iregexp
from awere.base.schema.model import (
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
    fields_of,
)

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)


class ValidationError(ValueError):
    """A value does not conform to its schema; `pointer` locates the offending part."""

    def __init__(self, pointer: str, reason: str) -> None:
        super().__init__(f"{pointer or '/'}: {reason}")
        self.pointer = pointer
        self.reason = reason


def validate(
    schema: Schema, value: JsonValue, type_name: str | None = None
) -> JsonValue:
    """Check `value` against `type_name` (default: the schema's root) with defaults.

    Returns the value with defaults applied (an optional field without one stays absent). Raises `ValidationError` on the first
    problem found, in the order of the schema's fields.
    """
    return _run(_Validator(schema), value, type_name)


def find_objects(
    schema: Schema, value: JsonValue, type_name: str | None = None
) -> list[tuple[str, dict[str, str | int]]]:
    """The object references that `value` holds where the schema declares an object.

    `value` is validated against `type_name` (default: the schema's root) as by
    `validate`. Each reference is returned with its JSON pointer (RFC 6901) into
    `value`, `""` for a value that is one object; the list is sorted by pointer. A
    reference-shaped map anywhere else, an `any` member included, is exact data
    and is not returned (S5 5.5.2).

    Raises:
        ValidationError: If `value` does not conform.
    """
    validator = _Validator(schema, found=[])
    _run(validator, value, type_name)
    assert validator.found is not None
    return sorted(validator.found, key=lambda item: item[0])


def pointer_token(key: str) -> str:
    """One reference token of a JSON pointer: ``~`` is ``~0`` and ``/`` is ``~1``."""
    return key.replace("~", "~0").replace("/", "~1")


def resolve_pointer(value: JsonValue, pointer: str) -> JsonValue:
    """The member of `value` that a JSON pointer (RFC 6901) names.

    Raises:
        KeyError: If the pointer is malformed or names no member of `value`.
    """
    if pointer == "":
        return value
    if not pointer.startswith("/"):
        raise KeyError(f"JSON pointer {pointer!r} does not start with '/'")
    current: JsonValue = value
    for raw in pointer[1:].split("/"):
        if re.search(r"~[^01]|~$", raw):
            raise KeyError(f"JSON pointer {pointer!r} has a bad escape")
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(current, Mapping):
            if token not in current:
                raise KeyError(f"JSON pointer {pointer!r} names no member")
            current = current[token]
        elif isinstance(current, (list, tuple)):
            if not re.fullmatch(r"0|[1-9][0-9]*", token) or int(token) >= len(current):
                raise KeyError(f"JSON pointer {pointer!r} names no element")
            current = current[int(token)]
        else:
            raise KeyError(f"JSON pointer {pointer!r} names no member")
    return current


def _run(validator: _Validator, value: JsonValue, type_name: str | None) -> JsonValue:
    expression = validator.schema.resolve(type_name)
    name = type_name if type_name in validator.schema.types else None
    try:
        return cast(JsonValue, validator.value(expression, value, "", name))
    except RecursionError:
        raise ValidationError("", "value is nested too deeply") from None


def validate_type(
    schema: Schema,
    expression: SchemaType,
    value: JsonValue,
    name: str | None = None,
) -> JsonValue:
    """Check `value` against a type of the schema (it need not be a named type), as
    `validate` does; `name` is the type's name, for messages."""
    try:
        return cast(JsonValue, _Validator(schema).value(expression, value, "", name))
    except RecursionError:
        raise ValidationError("", "value is nested too deeply") from None


def validate_default(schema: Schema, field: Field) -> None:
    """Check that a field's default conforms to the field's type."""
    _Validator(schema).value(field.type, field.default, "")


def ascending(first: object, second: object) -> bool:
    """Whether `first` sorts strictly before `second` (two integers or two strings)."""
    if isinstance(first, str) and isinstance(second, str):
        return first < second
    if isinstance(first, int) and isinstance(second, int):
        return first < second
    return False


def _describe(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, int):
        return "an integer"
    if isinstance(value, float):
        return "a float"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, (list, tuple)):
        return "a list"
    if isinstance(value, dict):
        return "an object"
    return type(value).__name__


class _Validator:
    def __init__(
        self,
        schema: Schema,
        found: list[tuple[str, dict[str, str | int]]] | None = None,
    ) -> None:
        self.schema = schema
        self.found = found
        """The references at object positions with their pointers, when collected."""

    def value(
        self,
        expression: SchemaType,
        value: object,
        path: str,
        name: str | None = None,
    ) -> object:
        """A value of a type: of its structure first, then within its constraints.

        `name` is the name of the named type that `expression` defines, for messages."""
        match expression:
            case Primitive(name=base, constraints=constraints):
                result = self.primitive(base, value, path)
                if constraints is not None:
                    self.constrained(constraints, result, path)
                return result
            case Named(name=target):
                return self.value(self.schema.types[target], value, path, target)
            case EnumDef(values=values):
                if not isinstance(value, str):
                    raise ValidationError(
                        path, f"expected a string, got {_describe(value)}"
                    )
                if value not in values:
                    raise ValidationError(
                        path,
                        f"{value!r} is not a value of {name}"
                        if name
                        else f"{value!r} is not one of {', '.join(values)}",
                    )
                return value
            case StructDef(fields=fields):
                return self.struct(fields, value, path, ())
            case UnionDef():
                return self.union(name, expression, value, path)
            case ListOf(of=item, constraints=constraints):
                listed = [
                    self.value(item, element, f"{path}/{index}")
                    for index, element in enumerate(self.sequence(value, path))
                ]
                return self.sized(listed, constraints, path)
            case SetOf(of=item, constraints=constraints):
                elements = [
                    self.value(item, element, f"{path}/{index}")
                    for index, element in enumerate(self.sequence(value, path))
                ]
                for index in range(1, len(elements)):
                    if not ascending(elements[index - 1], elements[index]):
                        raise ValidationError(
                            f"{path}/{index}", "set elements must be sorted, no repeats"
                        )
                return self.sized(elements, constraints, path)
            case MapOf(of=item, constraints=constraints):
                if not isinstance(value, dict):
                    raise ValidationError(
                        path, f"expected an object, got {_describe(value)}"
                    )
                mapped = {
                    self.key(key, path): self.value(
                        item, element, f"{path}/{pointer_token(key)}"
                    )
                    for key, element in value.items()
                }
                return self.sized(mapped, constraints, path)
            case ObjectDef(media_types=media_types):
                return self.reference(media_types, value, path)
        raise AssertionError(expression)

    def sized[T: (list[object], dict[str, object])](
        self, result: T, constraints: Constraints | None, path: str
    ) -> T:
        if constraints is not None:
            self.constrained(constraints, result, path)
        return result

    def constrained(self, constraints: Constraints, value: object, path: str) -> None:
        """The constraints of a type on a value that has its structure already."""
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if constraints.min is not None and value < constraints.min:
                raise ValidationError(path, f"below the minimum {constraints.min}")
            if constraints.max is not None and value > constraints.max:
                raise ValidationError(path, f"above the maximum {constraints.max}")
            return
        assert isinstance(value, (str, list, dict))
        size = len(value)  # code points of a string, elements, entries
        if constraints.min_length is not None and size < constraints.min_length:
            raise ValidationError(
                path, f"length {size} is below the minimum {constraints.min_length}"
            )
        if constraints.max_length is not None and size > constraints.max_length:
            raise ValidationError(
                path, f"length {size} is above the maximum {constraints.max_length}"
            )
        if constraints.pattern is not None:
            assert isinstance(value, str)
            if not compile_iregexp(constraints.pattern).fullmatch(value):
                raise ValidationError(
                    path, f"does not match the pattern {constraints.pattern!r}"
                )

    def key(self, key: object, path: str) -> str:
        if not isinstance(key, str) or has_surrogate(key):
            raise ValidationError(path, "map keys are strings")
        return key

    def sequence(self, value: object, path: str) -> list[object] | tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise ValidationError(path, f"expected a list, got {_describe(value)}")
        return value

    def reference(
        self, media_types: tuple[str, ...], value: object, path: str
    ) -> dict[str, str | int]:
        if not isinstance(value, dict):
            raise ValidationError(path, f"expected a reference, got {_describe(value)}")
        for key in value:
            if key not in ("digest", "size", "media_type"):
                raise ValidationError(f"{path}/{key}", "unknown field")
        for key in ("digest", "size", "media_type"):
            if key not in value:
                raise ValidationError(f"{path}/{key}", "missing field")
        digest = value["digest"]
        if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
            raise ValidationError(
                f"{path}/digest", "expected 'sha256:' and 64 hex digits"
            )
        size = value["size"]
        if type(size) is not int:
            raise ValidationError(
                f"{path}/size", f"expected an integer, got {_describe(size)}"
            )
        if not 0 <= size <= INTEGER_MAX:
            raise ValidationError(f"{path}/size", "a size lies in 0 ... 2^64-1")
        media_type = value["media_type"]
        if media_type not in media_types:
            raise ValidationError(
                f"{path}/media_type", f"expected one of {', '.join(media_types)}"
            )
        result: dict[str, str | int] = {
            "digest": digest,
            "size": size,
            "media_type": cast(str, media_type),
        }
        if self.found is not None:
            self.found.append((path, dict(result)))
        return result

    def union(
        self, name: str | None, definition: UnionDef, value: object, path: str
    ) -> dict[str, object]:
        if not isinstance(value, dict):
            raise ValidationError(path, f"expected an object, got {_describe(value)}")
        by = definition.by
        if by not in value:
            raise ValidationError(f"{path}/{by}", "missing field")
        variant = value[by]
        if not isinstance(variant, str):
            raise ValidationError(f"{path}/{by}", "expected a string")
        if variant not in definition.variants:
            raise ValidationError(
                f"{path}/{by}",
                f"{variant!r} is not a variant of {name}"
                if name
                else f"{variant!r} is not one of {', '.join(definition.variants)}",
            )
        fields = fields_of(definition, variant)
        return {by: variant, **self.struct(fields, value, path, (by,))}

    def struct(
        self,
        fields: Mapping[str, Field],
        value: object,
        path: str,
        ignore: tuple[str, ...],
    ) -> dict[str, object]:
        if not isinstance(value, dict):
            raise ValidationError(path, f"expected an object, got {_describe(value)}")
        for key in value:
            if key not in fields and key not in ignore:
                raise ValidationError(f"{path}/{key}", "unknown field")
        result: dict[str, object] = {}
        for name, field in fields.items():
            if name in value:
                result[name] = self.value(field.type, value[name], f"{path}/{name}")
            elif field.optional:
                if field.default is not None:
                    result[name] = copy.deepcopy(field.default)
            else:
                raise ValidationError(f"{path}/{name}", "missing field")
        return result

    def primitive(self, name: str, value: object, path: str) -> object:
        match name:
            case "bool":
                if type(value) is not bool:
                    raise ValidationError(
                        path, f"expected a boolean, got {_describe(value)}"
                    )
            case "int":
                if type(value) is not int:
                    raise ValidationError(
                        path, f"expected an integer, got {_describe(value)}"
                    )
                if not INTEGER_MIN <= value <= INTEGER_MAX:
                    raise ValidationError(path, "integer outside -2^63 ... 2^64-1")
            case "number":
                if type(value) is int:
                    if not INTEGER_MIN <= value <= INTEGER_MAX:
                        raise ValidationError(path, "integer outside -2^63 ... 2^64-1")
                elif type(value) is float:
                    if not math.isfinite(value):
                        raise ValidationError(path, "floats are finite")
                else:
                    raise ValidationError(
                        path, f"expected a number, got {_describe(value)}"
                    )
            case "float":
                if type(value) is not float:
                    raise ValidationError(
                        path,
                        f"expected a float (written with . or e), got {_describe(value)}",
                    )
                if not math.isfinite(value):
                    raise ValidationError(path, "floats are finite")
            case "string":
                self.text(value, path)
            case "any":
                return self.portable(value, path)
            case _:
                raise AssertionError(name)
        return value

    def text(self, value: object, path: str) -> str:
        if not isinstance(value, str):
            raise ValidationError(path, f"expected a string, got {_describe(value)}")
        if has_surrogate(value):
            raise ValidationError(path, "strings hold no surrogate code points")
        return value

    def portable(self, value: object, path: str) -> object:
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int):
            return self.primitive("int", value, path)
        if isinstance(value, float):
            return self.primitive("float", value, path)
        if isinstance(value, str):
            return self.text(value, path)
        if isinstance(value, (list, tuple)):
            return [
                self.portable(element, f"{path}/{index}")
                for index, element in enumerate(value)
            ]
        if isinstance(value, dict):
            return {
                self.key(key, path): self.portable(
                    element, f"{path}/{pointer_token(key)}"
                )
                for key, element in value.items()
            }
        raise ValidationError(path, f"{type(value).__name__} is not a portable value")
