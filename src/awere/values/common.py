"""Portable values, identities, and protocol versions (S1)."""

from __future__ import annotations

import math
from collections.abc import ItemsView, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import NoReturn, cast

from awere.base.canonical import INTEGER_MAX, INTEGER_MIN, JsonValue, has_surrogate
from awere.base.digest import is_digest, sha256_text


@dataclass(frozen=True, slots=True, init=False, eq=False)
class FrozenMap(Mapping[str, "JsonValue"]):
    """An immutable, deterministically ordered string-keyed portable mapping.

    Equality follows the portable data model (spec S1 §1.3), not Python's:
    values must have the same type, so ``1``, ``1.0`` and ``True`` differ, and
    floats compare by bit pattern, so ``0.0`` and ``-0.0`` differ. A FrozenMap
    never equals a ``dict``.
    """

    _items: tuple[tuple[str, JsonValue], ...]

    def __init__(
        self,
        values: Mapping[str, object] | Iterable[tuple[str, object]] = (),
    ) -> None:
        raw_items = values.items() if isinstance(values, Mapping) else values
        normalized: dict[str, JsonValue] = {}
        for key, value in raw_items:
            if not isinstance(key, str):
                _refuse("portable mapping keys must be strings")
            if has_surrogate(key):
                _refuse("portable mapping keys cannot contain surrogate code points")
            if key in normalized:
                raise ValueError(f"duplicate portable mapping key: {key!r}")
            normalized[key] = freeze_portable(value)
        object.__setattr__(self, "_items", tuple(sorted(normalized.items())))

    def __getitem__(self, key: str) -> JsonValue:
        for candidate, value in self._items:
            if candidate == key:
                return value
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return (key for key, _ in self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, FrozenMap):
            return NotImplemented
        if len(self._items) != len(other._items):
            return False
        return all(
            key == other_key and portable_equal(value, other_value)
            for (key, value), (other_key, other_value) in zip(
                self._items, other._items, strict=True
            )
        )

    def __hash__(self) -> int:
        # Values that are equal under S1 are also equal under Python's ``==``, so
        # the ordinary tuple hash stays consistent with the stricter equality.
        return hash(self._items)

    def items(self) -> ItemsView[str, JsonValue]:
        """Iterate immutable entries without repeated linear key lookup."""
        return _FrozenItemsView(self)


type PortablePrimitive = None | bool | int | float | str


class _FrozenItemsView(ItemsView[str, JsonValue]):
    def __init__(self, mapping: FrozenMap) -> None:
        super().__init__(mapping)
        self._values = mapping

    def __iter__(self) -> Iterator[tuple[str, JsonValue]]:
        return iter(self._values._items)


def freeze_portable(value: object) -> JsonValue:
    """Validate and recursively freeze a portable value (spec S1 §1.1).

    Mutable sequences become tuples and mappings become :class:`FrozenMap`.
    Booleans stay distinct from integers, and integral floats stay floats.

    Raises:
        ContractValidationError: If a value or mapping key is outside the
            portable vocabulary (for example bytes, a set, another object or a
            non-string key), an integer lies outside -2^63 ... 2^64-1, a float is
            not finite, or a string or key contains a surrogate code point.
    """
    value_type = type(value)
    if value is None or value_type is bool:
        return cast("PortablePrimitive", value)
    if value_type is int:
        if not INTEGER_MIN <= cast(int, value) <= INTEGER_MAX:
            _refuse("portable integers must lie in -2^63 ... 2^64-1")
        return cast(int, value)
    if value_type is str:
        if has_surrogate(cast(str, value)):
            _refuse("portable strings cannot contain surrogate code points")
        return cast(str, value)
    if value_type is float:
        if not math.isfinite(cast(float, value)):
            _refuse("portable floats must be finite")
        return cast(float, value)
    if isinstance(value, FrozenMap):
        return value
    if isinstance(value, Mapping):
        return FrozenMap(value)
    if isinstance(value, (list, tuple)):
        return tuple(freeze_portable(item) for item in value)
    _refuse(f"unsupported portable value type: {value_type.__name__}")


def portable_equal(left: object, right: object) -> bool:
    """Compare two portable values under the data-model equality of spec S1 §1.3.

    Values are equal only when they have the same portable type and value:
    ``1``, ``1.0`` and ``True`` all differ, and floats compare by bit pattern, so
    ``0.0`` and ``-0.0`` differ. Lists and tuples are both portable lists, and
    any string-keyed mapping is a portable map. Objects outside the portable
    vocabulary, such as identities or records, compare with their own ``==``.
    """
    left_type, right_type = type(left), type(right)
    if left_type in _SCALAR_TYPES or right_type in _SCALAR_TYPES:
        if left_type is not right_type:
            return False
        if left_type is float:
            return left == right and math.copysign(
                1.0, cast(float, left)
            ) == math.copysign(1.0, cast(float, right))
        return left == right
    if isinstance(left, FrozenMap) and isinstance(right, FrozenMap):
        return left == right
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            portable_equal(item, other) for item, other in zip(left, right, strict=True)
        )
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(
            portable_equal(item, right[key]) for key, item in left.items()
        )
    return left == right


_SCALAR_TYPES: frozenset[type] = frozenset({bool, int, float, str})


def is_exact_version(value: object, *accepted: int) -> bool:
    """Whether a decoded version field is exactly one of the accepted integers.

    A version is an integer: booleans and floats never match, so ``True`` and
    ``2.0`` are refused even though Python's ``==`` equates them with ``1`` and
    ``2`` (spec S1 §1.3).
    """
    return type(value) is int and value in accepted


def _refuse(message: str) -> NoReturn:
    # Imported late: the error module itself depends on FrozenMap.
    from awere.values.errors import ContractValidationError

    raise ContractValidationError(message)


@dataclass(frozen=True, slots=True)
class CitedObjectReference:
    """Portable reference to content held outside an inline payload."""

    scheme: str
    locator: str
    digest: str | None = None
    media_type: str | None = None
    size: int | None = None

    def __post_init__(self) -> None:
        for field_name in ("scheme", "locator"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"object {field_name} must be nonempty")
        if self.digest is not None and (
            not isinstance(self.digest, str) or not self.digest.strip()
        ):
            raise ValueError("object digest must be nonempty when present")
        if self.media_type is not None and (
            not isinstance(self.media_type, str) or not self.media_type.strip()
        ):
            raise ValueError("object media type must be nonempty when present")
        if self.size is not None:
            if type(self.size) is not int or self.size < 0:
                raise ValueError("object byte size must be a nonnegative integer")


@dataclass(frozen=True, slots=True)
class Sha256Digest:
    """Canonical lowercase SHA-256 digest identity."""

    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not is_digest(self.value):
            _refuse("SHA-256 digest is malformed")

    @classmethod
    def from_bytes(cls, data: bytes) -> Sha256Digest:
        """Hash exact bytes into a canonical identity."""
        return cls(sha256_text(data))
