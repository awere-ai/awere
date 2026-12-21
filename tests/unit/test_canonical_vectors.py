"""The awere-json-1 test vectors and the S1 float-layout prose match the encoder.

``spec/vectors/canonical-awere-json-1.json`` is the language-neutral statement of
S1 sections 1.1-1.7. Every vector runs through encoding, decoding and the canonical
check. The float layout of S1 section 1.5 is implemented here a second time,
straight from the prose, and compared with CPython ``repr`` over a large sample so
the prose itself is verified.
"""

from __future__ import annotations

import json
import math
import random
import struct
from decimal import ROUND_FLOOR, Decimal, localcontext
from pathlib import Path
from typing import Any, cast

import pytest

from awere.base.canonical import (
    canonical_bytes,
    parse_json_bytes,
    require_canonical_json,
    sha256_text,
)

_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "spec"
        / "vectors"
        / "canonical-awere-json-1.json"
    ).read_text(encoding="utf-8")
)
_REASONS = {
    "integer-range",
    "float-overflow",
    "nonfinite-token",
    "duplicate-key",
    "surrogate",
    "utf-8",
    "syntax",
}


def _float(pattern: str) -> float:
    return struct.unpack(">d", bytes.fromhex(pattern))[0]


def _build(node: dict[str, Any]) -> object:
    ((tag, value),) = node.items()
    if tag in ("null", "boolean", "string"):
        return value
    if tag == "integer":
        return int(value)
    if tag == "float":
        return _float(value)
    if tag == "list":
        return [_build(item) for item in value]
    assert tag == "map", tag
    built: dict[str, object] = {}
    for key, item in value:
        assert key not in built, key
        built[key] = _build(item)
    return built


def _assert_same(decoded: object, expected: object) -> None:
    """Assert S1 section 1.3 equality: same types, exact float bit patterns."""
    assert type(decoded) is type(expected), (decoded, expected)
    if type(expected) is float:
        assert struct.pack(">d", decoded) == struct.pack(">d", expected)
    elif type(expected) is list:
        decoded_list = cast(list[object], decoded)
        assert len(decoded_list) == len(expected)
        for left, right in zip(decoded_list, expected, strict=True):
            _assert_same(left, right)
    elif type(expected) is dict:
        decoded_map = cast(dict[str, object], decoded)
        expected_map = cast(dict[str, object], expected)
        assert decoded_map.keys() == expected_map.keys()
        for key, item in expected_map.items():
            _assert_same(decoded_map[key], item)
    else:
        assert decoded == expected


def _input(vector: dict[str, str]) -> bytes:
    if "input_hex" in vector:
        return bytes.fromhex(vector["input_hex"])
    return vector["input"].encode("utf-8")


def _ids(section: str) -> list[str]:
    return [vector["id"] for vector in _VECTORS[section]]


def test_vector_file_is_self_describing_and_well_formed() -> None:
    assert _VECTORS["encoding"] == "awere-json-1"
    assert set(_VECTORS["layout"]) >= {"value", "valid", "invalid", "noncanonical"}
    ids = _ids("valid") + _ids("invalid") + _ids("noncanonical")
    assert len(ids) == len(set(ids))
    assert {vector["reason"] for vector in _VECTORS["invalid"]} == _REASONS


@pytest.mark.parametrize("vector", _VECTORS["valid"], ids=_ids("valid"))
def test_valid_vector_encodes_decodes_and_passes_the_canonical_check(
    vector: dict[str, Any],
) -> None:
    value = _build(vector["value"])
    expected = vector["canonical"].encode("utf-8")
    assert canonical_bytes(value) == expected
    assert sha256_text(expected) == vector["sha256"]
    _assert_same(parse_json_bytes(expected), value)
    _assert_same(require_canonical_json(expected), value)


@pytest.mark.parametrize("vector", _VECTORS["invalid"], ids=_ids("invalid"))
def test_invalid_vector_is_refused_by_the_decoder(vector: dict[str, str]) -> None:
    data = _input(vector)
    with pytest.raises(ValueError):
        parse_json_bytes(data)
    with pytest.raises(ValueError):
        require_canonical_json(data)
    if vector["reason"] == "integer-range":
        with pytest.raises(ValueError, match="integers must lie"):
            canonical_bytes(json.loads(data))


@pytest.mark.parametrize("vector", _VECTORS["noncanonical"], ids=_ids("noncanonical"))
def test_noncanonical_vector_decodes_but_fails_the_canonical_check(
    vector: dict[str, str],
) -> None:
    data = _input(vector)
    expected = vector["canonical"].encode("utf-8")
    assert canonical_bytes(parse_json_bytes(data)) == expected
    with pytest.raises(ValueError, match="not canonical"):
        require_canonical_json(data)
    require_canonical_json(expected)


@pytest.mark.parametrize(
    "value",
    (float("nan"), float("inf"), -float("inf"), 2**64, -(2**63) - 1),
)
def test_values_outside_the_data_model_have_no_encoding(value: object) -> None:
    with pytest.raises(ValueError):
        canonical_bytes(value)


# --- S1 section 1.5, implemented from the prose -------------------------------


def _layout(x: float, digits_of: Any) -> str:
    """Write ``x`` following steps 1, 3, 4 and 5 of S1 section 1.5."""
    if x == 0:
        return "-0.0" if math.copysign(1.0, x) < 0 else "0.0"
    digits, k = digits_of(abs(x))
    n, e = len(digits), k - 1
    sign = "-" if x < 0 else ""
    if -4 <= e < 16:
        if e >= 0:
            whole = digits[: e + 1] + "0" * max(0, e + 1 - n)
            return f"{sign}{whole}.{digits[e + 1 :] or '0'}"
        return f"{sign}0.{'0' * (-e - 1)}{digits}"
    fraction = f".{digits[1:]}" if n > 1 else ""
    return f"{sign}{digits[0]}{fraction}e{'+' if e >= 0 else '-'}{abs(e):02d}"


def _repr_digits(magnitude: float) -> tuple[str, int]:
    """Extract the step-2 digits and ``k`` from ``repr``, ignoring its layout."""
    mantissa, _, exponent = repr(magnitude).partition("e")
    whole, _, fraction = mantissa.partition(".")
    combined = whole + fraction
    leading = len(combined) - len(combined.lstrip("0"))
    k = len(whole) + int(exponent or "0") - leading
    return combined.strip("0"), k


def _shortest_digits(magnitude: float) -> tuple[str, int]:
    """Step 2 by exact search: shortest, then nearest, then even last digit."""
    exact = Decimal(magnitude)
    with localcontext() as context:
        context.prec = 2000
        top = exact.adjusted()
        for count in range(1, 18):
            quantum = Decimal(1).scaleb(top - count + 1)
            low = (exact / quantum).to_integral_value(ROUND_FLOOR) * quantum
            candidates = {low, low + quantum} if low != exact else {low}
            qualified = [
                candidate
                for candidate in candidates
                if candidate > 0 and float(candidate) == magnitude
            ]
            if qualified:
                best = min(
                    qualified,
                    key=lambda candidate: (
                        abs(candidate - exact),
                        int(candidate / quantum) % 2,
                    ),
                )
                _, digits, exponent = best.normalize().as_tuple()
                assert isinstance(exponent, int)
                text = "".join(map(str, digits))
                return text, len(text) + exponent
    raise AssertionError(f"no digit string of at most 17 digits for {magnitude!r}")


def _edge_floats() -> list[float]:
    values = [
        _float(vector["value"]["float"])
        for vector in _VECTORS["valid"]
        if "float" in vector["value"]
    ]
    for exponent in range(-325, 309):
        for mantissa in (1.0, 2.5, 9.999999999999998):
            try:
                value = float(f"{mantissa}e{exponent}")
            except OverflowError:
                continue
            if math.isfinite(value):
                values.extend((value, -value, math.nextafter(value, math.inf)))
    for boundary in (1e-5, 1e-4, 1e15, 1e16, 2.0**53, 2.0**63, 2.0**64):
        values.extend(
            (
                math.nextafter(boundary, 0.0),
                boundary,
                math.nextafter(boundary, math.inf),
            )
        )
    values.extend((5e-324, 2.2250738585072014e-308, 1.7976931348623157e308, 0.0))
    return [value for value in values if math.isfinite(value)]


def _random_floats(count: int, seed: int) -> list[float]:
    generator = random.Random(seed)
    values: list[float] = []
    while len(values) < count:
        if generator.random() < 0.5:
            value = _float(f"{generator.getrandbits(64):016x}")
        else:
            value = generator.uniform(-10, 10) * 10.0 ** generator.randint(-8, 20)
        if math.isfinite(value):
            values.append(value)
    return values


def test_s1_float_layout_prose_reproduces_repr() -> None:
    for value in _edge_floats() + _random_floats(200_000, seed=20261012):
        expected = repr(value)
        assert _layout(value, _repr_digits) == expected, expected
        assert canonical_bytes(value) == expected.encode("ascii")


def test_s1_shortest_digit_rule_selects_the_repr_digits() -> None:
    sample = _edge_floats()[::7] + _random_floats(3_000, seed=8785)
    for value in sample:
        if value != 0:
            assert _shortest_digits(abs(value)) == _repr_digits(abs(value)), value
    for value in sample[:500]:
        assert _layout(value, _shortest_digits) == repr(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    (
        (1.0, "1.0"),
        (-0.0, "-0.0"),
        (0.1, "0.1"),
        (100.0, "100.0"),
        (1234567890123456.0, "1234567890123456.0"),
        (1e16, "1e+16"),
        (1.5e300, "1.5e+300"),
        (0.0001, "0.0001"),
        (0.00001, "1e-05"),
        (2.5e-7, "2.5e-07"),
        (5e-324, "5e-324"),
    ),
)
def test_s1_example_table(value: float, expected: str) -> None:
    assert _layout(value, _shortest_digits) == expected
    assert canonical_bytes(value) == expected.encode("ascii")
