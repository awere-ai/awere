"""Low-dependency canonical JSON helpers for durable AWERE boundaries.

The canonical form is ``awere-json-1`` (spec S1 §1.4-1.6). Integers and floats are
distinct portable types: integers lie in -2^63 ... 2^64-1, floats are finite, and
strings contain no surrogate code points.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from enum import Enum
from typing import cast

type JsonValue = (
    None | bool | int | float | str | Sequence[JsonValue] | Mapping[str, JsonValue]
)
"""A JSON value of the portable profile (S1 §1.4): null, boolean, integer, float,
string, array (any sequence, such as a list or tuple) or object with string keys. Integers
and floats are distinct types. A type checker also lets `bytes` through, since it is a
sequence of integers; `canonical_json_bytes` refuses it with a `TypeError`."""

type CanonicalPrimitive = None | bool | int | float | str
type CanonicalValue = (
    CanonicalPrimitive | tuple[CanonicalValue, ...] | dict[str, CanonicalValue]
)

INTEGER_MIN = -(2**63)
"""Smallest portable integer (S1 §1.1)."""
INTEGER_MAX = 2**64 - 1
"""Largest portable integer (S1 §1.1)."""
_SURROGATE = re.compile("[\ud800-\udfff]")
# Strict UTF-8 decoding already refuses raw surrogates, so only a ``\u`` escape
# can put one into decoded text. A false positive (an escaped backslash before
# ``ud800``) only costs one walk over the decoded value.
_ESCAPED_SURROGATE = re.compile(r"\\u[dD][89a-fA-F]")


class _ProfileError(ValueError):
    """A syntactically valid JSON text holds a value outside the portable profile."""


def canonical_json_bytes(value: JsonValue) -> bytes:
    """Serialize a portable value with one deterministic representation.

    Raises:
        TypeError: If a value or map key is outside the portable vocabulary.
        ValueError: If a float is not finite, an integer lies outside
            -2^63 ... 2^64-1, a string or key contains a surrogate code point, or
            a map repeats a key.
    """
    return canonical_bytes(value)


def canonical_bytes(value: object) -> bytes:
    """`canonical_json_bytes` for any value; the library's own callers check the type.

    Raises:
        TypeError: If a value or map key is outside the portable vocabulary.
        ValueError: If a float is not finite, an integer lies outside
            -2^63 ... 2^64-1, a string or key contains a surrogate code point, or
            a map repeats a key.
    """
    return _dumps(_normalize(value)).encode("utf-8")


def parse_json_bytes(data: bytes) -> object:
    """Parse strict UTF-8 JSON under the portable value profile.

    Duplicate keys, ``NaN`` and ``Infinity`` tokens, escaped or raw surrogate code
    points, integer literals outside -2^63 ... 2^64-1 and float literals that
    overflow binary64 are refused with ``ValueError``.
    """
    if not isinstance(data, bytes):
        raise TypeError("canonical JSON input must be bytes")
    try:
        text = data.decode("utf-8", errors="strict")
        value = _DECODER.decode(text)
    except _ProfileError as error:
        raise ValueError(str(error)) from None
    except RecursionError:
        raise ValueError("value nested too deeply") from None
    except ValueError as error:
        raise ValueError("input is not strict UTF-8 JSON") from error
    if _ESCAPED_SURROGATE.search(text) is not None and _contains_surrogate(value):
        raise ValueError("canonical JSON strings cannot contain surrogate code points")
    return value


def require_canonical_json(data: bytes) -> object:
    """Parse JSON and require that its bytes already use canonical encoding."""
    value = parse_json_bytes(data)
    # Strict parsing produced only JSON-native containers and in-profile scalars,
    # so the value re-encodes directly without normalization.
    try:
        encoded = _dumps(value).encode("utf-8")
    except RecursionError as error:
        raise ValueError("JSON nesting exceeds the decoder's bound") from error
    if encoded != data:
        raise ValueError("JSON bytes are not canonical")
    return value


def sha256_text(data: bytes) -> str:
    """Return the canonical lowercase SHA-256 identity for exact bytes."""
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _dumps(value: object) -> str:
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _normalize(value: object) -> CanonicalValue:
    if value is None or type(value) is bool:
        return cast("CanonicalPrimitive", value)
    if type(value) is int:
        return _require_integer(value)
    if type(value) is str:
        return _require_text(value)
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("canonical JSON numbers must be finite")
        return value
    if isinstance(value, Enum):
        return _normalize(value.value)
    if type(value) is dict or isinstance(value, Mapping):
        normalized: dict[str, CanonicalValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("canonical JSON object keys must be strings")
            _require_text(key)
            if key in normalized:
                raise ValueError(f"duplicate canonical JSON key: {key!r}")
            normalized[key] = _normalize(item)
        return normalized
    if (
        type(value) is list
        or type(value) is tuple
        or (
            isinstance(value, Sequence)
            and not isinstance(value, (str, bytes, bytearray, memoryview))
        )
    ):
        return tuple(_normalize(item) for item in value)
    raise TypeError(f"unsupported canonical JSON value: {type(value).__name__}")


_INTEGER_RANGE = "canonical JSON integers must lie in -2^63 ... 2^64-1"


def _require_integer(value: int) -> int:
    if not INTEGER_MIN <= value <= INTEGER_MAX:
        raise ValueError(_INTEGER_RANGE)
    return value


def _require_text(value: str) -> str:
    if has_surrogate(value):
        raise ValueError("canonical JSON strings cannot contain surrogate code points")
    return value


def has_surrogate(text: str) -> bool:
    """Whether text holds a surrogate code point, which no portable string may."""
    return not text.isascii() and _SURROGATE.search(text) is not None


def _contains_surrogate(value: object) -> bool:
    pending = [value]
    while pending:
        item = pending.pop()
        if type(item) is str:
            if _SURROGATE.search(item) is not None:
                return True
        elif type(item) is list:
            pending.extend(item)
        elif type(item) is dict:
            pending.extend(item)
            pending.extend(item.values())
    return False


def _parse_integer(literal: str) -> int:
    if len(literal.lstrip("-")) > 20:
        raise _ProfileError(_INTEGER_RANGE)
    value = int(literal)
    if not INTEGER_MIN <= value <= INTEGER_MAX:
        raise _ProfileError(_INTEGER_RANGE)
    return value


def _parse_float(literal: str) -> float:
    value = float(literal)
    if math.isinf(value):
        raise _ProfileError("canonical JSON numbers must be finite")
    return value


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> object:
    raise ValueError(f"nonportable JSON number: {value}")


_DECODER = json.JSONDecoder(
    object_pairs_hook=_strict_object,
    parse_constant=_reject_constant,
    parse_int=_parse_integer,
    parse_float=_parse_float,
)
"""The one strict decoder of `parse_json_bytes`: `json.loads` with hooks would build a
decoder and its scanner at every call."""


__all__ = ["JsonValue", "canonical_json_bytes"]
