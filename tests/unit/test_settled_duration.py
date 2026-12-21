"""S7B 7B.4: a settlement's `{duration}` is canonical Duration text."""

from __future__ import annotations

from fractions import Fraction

import pytest

from awere.schedule.network import cost_of, settled_duration


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("0", Fraction(0)),
        ("1", Fraction(1)),
        ("99", Fraction(99)),
        ("1/3", Fraction(1, 3)),
    ],
)
def test_canonical_durations_are_read(text: str, value: Fraction) -> None:
    assert settled_duration(text) == value
    exchange = cost_of({"charge": {"duration": text}})
    assert exchange is not None and exchange.duration == value


@pytest.mark.parametrize("text", ["2/4", "3/1", "01", "1.5", "-1", " 1", "1/0", 1])
def test_other_forms_are_refused(text: object) -> None:
    with pytest.raises((ValueError, TypeError)):
        settled_duration(text)
