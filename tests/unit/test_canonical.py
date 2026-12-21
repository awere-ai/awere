"""Strict canonical verification and custom portable-container compatibility."""

from collections import UserDict, UserList
from enum import IntEnum, StrEnum
from typing import cast

import pytest

from awere.base.canonical import (
    JsonValue,
    canonical_bytes,
    canonical_json_bytes,
    require_canonical_json,
)
from awere.values.common import FrozenMap


@pytest.mark.parametrize(
    "document",
    (
        b"null",
        b"false",
        b"18446744073709551615",
        b"-9223372036854775808",
        b"-0.0",
        b"1e+100",
        '{"a":[null,true,-3,1.5],"z":"é\\n"}'.encode(),
        b'{"nested":{"keys":[{},[]]}}',
    ),
)
def test_canonical_verification_preserves_exact_bytes(document: bytes) -> None:
    assert canonical_bytes(require_canonical_json(document)) == document


@pytest.mark.parametrize(
    "document",
    (
        b'{"z":0,"a":1}',
        b'{"a": 1}',
        b'{"a":1,"a":2}',
        b'{"nested":{"a":1,"a":2}}',
        b"NaN",
        b"Infinity",
        b"-Infinity",
        b"1e999",
        b"[1e999]",
        b'{"a":-1e999}',
        b"1.00",
        b"-0",
        b'"\\u0061"',
        b'"\\ud800"',
        b'{"\\udc00":1}',
        b'"\xff"',
        b'"\xed\xa0\x80"',
        b"18446744073709551616",
        b"-9223372036854775809",
        b"123456789012345678901234567890",
    ),
)
def test_canonical_verification_rejects_noncanonical_and_nonportable_bytes(
    document: bytes,
) -> None:
    with pytest.raises(ValueError):
        require_canonical_json(document)


def test_canonical_normalization_preserves_nonbuiltin_container_semantics() -> None:
    class Number(IntEnum):
        ONE = 1

    class Text(StrEnum):
        WORD = "word"

    class CustomDict(dict):
        def items(self):
            return (("custom", UserList([Number.ONE, Text.WORD])),)

    expected = b'{"custom":[1,"word"]}'
    assert canonical_bytes(CustomDict(ignored=True)) == expected
    assert canonical_bytes(UserDict(custom=UserList([1, "word"]))) == expected
    assert (
        canonical_bytes(FrozenMap(custom for custom in [("custom", [1, "word"])]))
        == expected
    )
    with pytest.raises(TypeError, match="keys must be strings"):
        canonical_bytes({1: "bad"})
    with pytest.raises(ValueError, match="numbers must be finite"):
        require_canonical_json(b"[1e999]")
    with pytest.raises(ValueError, match="surrogate"):
        require_canonical_json(b'"\\ud800"')


@pytest.mark.parametrize(
    "value",
    (2**64, -(2**63) - 1, 10**30, "\ud800", ["a\udfffb"], {"\ud83d": 1}),
)
def test_canonical_encoding_refuses_values_outside_the_portable_profile(
    value: object,
) -> None:
    with pytest.raises(ValueError, match="integers must lie|surrogate"):
        canonical_bytes(value)


def test_canonical_encoding_admits_the_integer_range_bounds_and_scalar_text() -> None:
    assert canonical_bytes(2**64 - 1) == b"18446744073709551615"
    assert canonical_bytes(-(2**63)) == b"-9223372036854775808"
    assert canonical_bytes({"\U0001f600": "\u2028"}) == (
        '{"\U0001f600":"\u2028"}'.encode()
    )
    assert require_canonical_json(b'"\\\\ud800"') == "\\ud800"


@pytest.mark.parametrize(
    "value", [b"raw", bytearray(b"raw"), {"a": [b"raw"]}, (1, memoryview(b"x"))]
)
def test_bytes_are_not_json_values_whatever_a_type_checker_says(value: object) -> None:
    # `bytes` is a Sequence[int] to a type checker, so `JsonValue` admits it statically.
    with pytest.raises(TypeError, match="unsupported canonical JSON value: "):
        canonical_json_bytes(cast(JsonValue, value))
