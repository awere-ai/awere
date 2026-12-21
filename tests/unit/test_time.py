"""Exact durations, timebase planning, tick conversion and positions (S4 4.1-4.2)."""

from __future__ import annotations

import ast
import inspect
from fractions import Fraction

import pytest
from awere_sdk import _duration as duration

from awere.base.duration import (
    DEFAULT_TIMEBASE,
    TICK_LIMIT,
    YEAR_SECONDS,
    DurationError,
    TimebaseRefusal,
    check_tick_range,
    format_duration,
    parse_duration,
    plan_timebase,
    tick_range_seconds,
    timebase_for,
    to_ticks,
)
from awere.logical_time import position
from awere.logical_time.position import Position, after, lower_bound, out


def test_parse_and_format_round_trip() -> None:
    for text in ("0", "7", "1/3", "22/7"):
        assert format_duration(parse_duration(text)) == text
    assert parse_duration("10/4") == Fraction(5, 2)


def test_parse_refuses_numbers_that_are_not_text() -> None:
    with pytest.raises(TypeError):
        parse_duration(0.5)  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError):
        parse_duration(3)  # ty: ignore[invalid-argument-type]


def test_format_refuses_negative_durations() -> None:
    with pytest.raises(DurationError):
        format_duration(Fraction(-1))


def test_parse_refuses_absurdly_long_digit_strings() -> None:
    with pytest.raises(DurationError):
        parse_duration("9" * 10_000)


def test_timebase_for_is_the_lcm_with_the_base() -> None:
    assert timebase_for([]) == DEFAULT_TIMEBASE
    assert timebase_for([Fraction(1, 3), Fraction(1, 6)]) == 3 * DEFAULT_TIMEBASE
    assert timebase_for([Fraction(1, 3)], base=6) == 6
    assert timebase_for([Fraction(1, 4)], base=6) == 12
    with pytest.raises(DurationError):
        timebase_for([], base=0)


def test_rounded_reports_both_values() -> None:
    inexact = to_ticks(Fraction(1, 3), DEFAULT_TIMEBASE)
    assert not inexact.exact
    assert inexact.reported == Fraction(1, 3)
    assert inexact.rounded > inexact.reported
    assert inexact.rounded - inexact.reported < Fraction(1, DEFAULT_TIMEBASE)
    assert to_ticks(Fraction(1, 4), DEFAULT_TIMEBASE).exact


def test_rounding_never_moves_earlier() -> None:
    for numerator in range(0, 40):
        for denominator in (1, 3, 7, 11, 1_000_000_007):
            value = Fraction(numerator, denominator)
            assert to_ticks(value, DEFAULT_TIMEBASE).rounded >= value


def test_to_ticks_refuses_negative_and_bad_timebase() -> None:
    with pytest.raises(DurationError):
        to_ticks(Fraction(-1, 2), 10)
    with pytest.raises(DurationError):
        to_ticks(Fraction(1), 0)


def test_tick_range_boundary_is_inclusive() -> None:
    assert tick_range_seconds(1) == TICK_LIMIT
    assert check_tick_range(1, Fraction(TICK_LIMIT)) is None
    refusal = check_tick_range(1, Fraction(TICK_LIMIT) + 1)
    assert isinstance(refusal, TimebaseRefusal)


def test_refusal_names_stopped_why_and_fix() -> None:
    refusal = plan_timebase([], end=Fraction(10**12))
    assert isinstance(refusal, TimebaseRefusal)
    assert "1000000000" in refusal.stopped
    assert "end time" in refusal.why
    assert "explicitly" in refusal.fix
    year = plan_timebase([Fraction(1, 10**13)])
    assert isinstance(year, TimebaseRefusal)
    assert "one year" in year.why


def test_default_timebase_covers_a_year_and_centuries() -> None:
    assert tick_range_seconds(DEFAULT_TIMEBASE) > 500 * YEAR_SECONDS
    assert plan_timebase([]) == DEFAULT_TIMEBASE
    assert plan_timebase([Fraction(1, 3)], end=Fraction(100)) == 3 * DEFAULT_TIMEBASE


def test_explicit_timebase_is_used_as_given() -> None:
    assert plan_timebase([Fraction(1, 3)], end=Fraction(10**15), explicit=7) == 7


def test_positions_are_totally_ordered_lexicographically() -> None:
    points = [Position(t, m) for t in (0, 1, 5) for m in (0, 1, 3)]
    assert sorted(reversed(points)) == points
    assert Position(1, 99) < Position(2, 0)
    assert Position(2, 0) < Position(2, 1)
    assert Position(3) == Position(3, 0)
    assert len({Position(3, 1), Position(3, 1)}) == 1


def test_positions_refuse_negative_parts() -> None:
    with pytest.raises(ValueError):
        Position(-1, 0)
    with pytest.raises(ValueError):
        Position(0, -1)


def test_after_and_out_follow_the_lower_bound() -> None:
    start = Position(10, 2)
    assert after(start) == Position(10, 3)
    assert out(start, 0) == after(start)
    assert out(start, 7) == Position(17, 0)
    assert lower_bound(start, 10) == Position(10, 3)
    assert lower_bound(start, 11) == Position(11, 0)
    with pytest.raises(ValueError):
        lower_bound(start, 9)
    with pytest.raises(ValueError):
        out(start, -1)


def test_out_is_strictly_later_and_monotone() -> None:
    for lookahead in (0, 1, 5):
        for t in (0, 3):
            for m in (0, 4):
                point = Position(t, m)
                assert out(point, lookahead) > point
                assert out(after(point), lookahead) >= out(point, lookahead)


def test_time_modules_use_no_floating_point() -> None:
    for module in (duration, position):
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant):
                assert not isinstance(node.value, float)
            if isinstance(node, ast.Name):
                assert node.id != "float"
