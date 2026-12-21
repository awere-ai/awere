"""``spec/vectors/time-1.json`` reproduces through the reference time module."""

from __future__ import annotations

from fractions import Fraction

import pytest

from awere.base.duration import (
    DurationError,
    TimebaseRefusal,
    format_duration,
    parse_duration,
    plan_timebase,
    to_ticks,
)
from awere.logical_time.position import Position, after, out
from tests.support.vectors import VectorCase, vector_cases


def _position(value: object) -> Position:
    assert isinstance(value, list) and len(value) == 2
    t_ticks, microstep = value
    assert isinstance(t_ticks, int) and isinstance(microstep, int)
    return Position(t_ticks, microstep)


def _pair(position: Position) -> list[int]:
    return [position.t_ticks, position.microstep]


def _text(value: object) -> Fraction:
    assert isinstance(value, str)
    return parse_duration(value)


def _run(spec: dict[str, object]) -> object:
    match spec["kind"]:
        case "parse":
            try:
                return {"seconds": format_duration(_text(spec["text"]))}
            except DurationError:
                return {"error": True}
        case "ticks":
            timebase = spec["timebase"]
            assert isinstance(timebase, int)
            try:
                rounded = to_ticks(_text(spec["duration"]), timebase)
            except DurationError:
                return {"error": True}
            return {
                "ticks": rounded.ticks,
                "exact": rounded.exact,
                "rounded": format_duration(rounded.rounded),
            }
        case "timebase":
            durations = spec["durations"]
            assert isinstance(durations, list)
            end = spec.get("end")
            explicit = spec.get("explicit")
            assert explicit is None or isinstance(explicit, int)
            planned = plan_timebase(
                [_text(item) for item in durations],
                end=None if end is None else _text(end),
                explicit=explicit,
            )
            if isinstance(planned, TimebaseRefusal):
                return {"refused": True}
            return {"timebase": planned}
        case "compare":
            first, second = _position(spec["a"]), _position(spec["b"])
            return (first > second) - (first < second)
        case "after":
            return _pair(after(_position(spec["position"])))
        case "out":
            lookahead = spec["lookahead"]
            assert isinstance(lookahead, int)
            return _pair(out(_position(spec["position"]), lookahead))
    raise AssertionError(f"unknown operation {spec['kind']!r}")


@pytest.mark.parametrize("case", vector_cases("time-1.json"))
def test_time_vector(case: VectorCase) -> None:
    assert _run(case.input) == case.expected
