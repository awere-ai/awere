"""Tests for portable values and object references."""

from dataclasses import FrozenInstanceError
from typing import cast

import pytest

from awere.values.common import (
    CitedObjectReference,
    FrozenMap,
    freeze_portable,
    portable_equal,
)
from awere.values.errors import ContractValidationError


def test_portable_values_are_recursively_frozen_from_mutable_callers() -> None:
    """Caller mutation cannot change an accepted portable value."""
    source: dict[str, object] = {"items": [1, {"role": "original"}]}

    frozen = freeze_portable(source)
    cast(list[object], source["items"])[1] = {"role": "changed"}

    assert frozen == FrozenMap({"items": (1, FrozenMap({"role": "original"}))})
    with pytest.raises(FrozenInstanceError):
        setattr(cast(FrozenMap, frozen), "_items", ())


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_portable_floats_are_rejected(value: float) -> None:
    """Portable values never admit JSON's nonstandard non-finite numbers."""
    with pytest.raises(ValueError, match="finite"):
        freeze_portable(value)


def test_non_string_mapping_keys_are_rejected() -> None:
    """Portable mappings use string keys only."""
    with pytest.raises(ContractValidationError, match="keys"):
        freeze_portable({1: "value"})


def test_cited_object_sizes_have_a_portable_nonnegative_bound() -> None:
    """Artifact sizes are nonnegative integers."""
    assert CitedObjectReference("sha256", "objects/abc", size=0).size == 0
    with pytest.raises(ValueError):
        CitedObjectReference("sha256", "objects/abc", size=-1)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (1, 1.0),
        (1, True),
        (0, False),
        (1.0, True),
        (0.0, -0.0),
        ("1", 1),
        ((1,), (1.0,)),
        (FrozenMap({"a": 1}), FrozenMap({"a": 1.0})),
    ],
)
def test_portable_values_of_different_type_or_bits_are_unequal(
    left: object, right: object
) -> None:
    """S1 §1.3 equality: same type and value, floats by bit pattern."""
    assert not portable_equal(left, right)
    assert not portable_equal(right, left)
    assert FrozenMap({"value": left}) != FrozenMap({"value": right})
    assert FrozenMap({"value": (left,)}) != FrozenMap({"value": (right,)})


def test_frozen_map_equality_and_hashing_are_type_strict() -> None:
    """Sets and dictionaries keep maps apart that Python equality would merge."""
    values = [
        FrozenMap({"a": 1}),
        FrozenMap({"a": 1.0}),
        FrozenMap({"a": True}),
        FrozenMap({"a": 0.0}),
        FrozenMap({"a": -0.0}),
        FrozenMap({"a": 0}),
    ]

    assert len(set(values)) == len(values)
    assert FrozenMap({"a": (1, {"b": -0.0})}) == FrozenMap({"a": [1, {"b": -0.0}]})
    assert hash(FrozenMap({"a": (1, {"b": 2.5})})) == hash(
        FrozenMap({"a": [1, {"b": 2.5}]})
    )
    assert FrozenMap({"a": 1}) != {"a": 1}


def test_portable_equality_treats_lists_and_maps_by_portable_type() -> None:
    """Lists and tuples are portable lists; any string-keyed mapping is a map."""
    assert portable_equal([1, {"a": 2.0}], (1, FrozenMap({"a": 2.0})))
    assert not portable_equal([1, {"a": 2}], (1, FrozenMap({"a": 2.0})))
    assert not portable_equal({"a": 1}, {"a": 1, "b": 2})
    assert not portable_equal((), FrozenMap())
    assert portable_equal(None, None)
    assert not portable_equal(None, 0)


@pytest.mark.parametrize("value", [2**64 - 1, -(2**63), 0, True, -0.0, 5e-324])
def test_portable_boundaries_are_accepted_with_their_type(value: object) -> None:
    """The S1 integer range is inclusive and bool stays distinct from int."""
    frozen = freeze_portable(value)

    assert type(frozen) is type(value)
    assert portable_equal(frozen, value)


@pytest.mark.parametrize(
    "value",
    [
        2**64,
        -(2**63) - 1,
        "\ud800",
        "text \udfff",
        {"\ud83d": 1},
        [1, {"a": 2**70}],
        float("inf"),
    ],
)
def test_values_outside_the_data_model_are_refused_at_construction(
    value: object,
) -> None:
    """Range, surrogate and finiteness errors surface before any encoding."""
    with pytest.raises(ContractValidationError):
        freeze_portable(value)
    with pytest.raises(ContractValidationError):
        FrozenMap({"value": value})


@pytest.mark.parametrize("value", [b"bytes", bytearray(b"x"), {1, 2}, object()])
def test_unsupported_portable_types_are_refused_at_construction(value: object) -> None:
    """Bytes, sets and arbitrary objects are not portable values."""
    with pytest.raises(ContractValidationError, match="unsupported portable value"):
        freeze_portable(value)
    with pytest.raises(ContractValidationError, match="unsupported portable value"):
        FrozenMap({"value": value})
