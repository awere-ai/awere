"""``spec/vectors/time-1.json`` reproduces through the SDK's duration module.

The framework suite covers position comparisons and scheduling.
"""

from __future__ import annotations

from fractions import Fraction

import pytest
from sdk_vectors import VectorCase, load_vector_cases

from awere_sdk._duration import (
    DurationError,
    TimebaseRefusal,
    format_duration,
    parse_duration,
    plan_timebase,
    to_ticks,
)

_FRAMEWORK_ONLY = frozenset({"compare", "after", "out"})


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
    raise AssertionError(f"unknown operation {spec['kind']!r}")


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(case, id=case.name)
        for case in load_vector_cases("time-1.json")
        if case.input["kind"] not in _FRAMEWORK_ONLY
    ],
)
def test_time_vector(case: VectorCase) -> None:
    assert _run(case.input) == case.expected
