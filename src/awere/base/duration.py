"""Exact logical durations, the run timebase and conversion to ticks (spec S4 4.2).

Logical time is a nonnegative exact rational number of seconds. Nothing here uses
floating point: durations are `Fraction` values parsed from decimal text, the
timebase R is an integer number of ticks per second, and conversion rounds up.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction

DEFAULT_TIMEBASE = 10**9
"""Ticks per second when nothing extends it (S4 4.2 item 2)."""
TICK_LIMIT = 2**64
"""Number of distinct tick values; a tick count lies in 0 ... TICK_LIMIT - 1."""
YEAR_SECONDS = Fraction(365 * 24 * 3600)
"""The span a run without a logical end time must be able to cover (S4 4.2 item 2)."""

_DURATION = re.compile(r"([0-9]+)(?:/([0-9]+))?", re.ASCII)


class DurationError(ValueError):
    """Duration text or a tick conversion is outside S4 4.2."""


def parse_duration(text: str) -> Fraction:
    """Parse ``"n"`` or ``"n/d"`` (decimal digits, ``d`` > 0) into an exact rational.

    The result is reduced, so ``"2/4"`` is ``1/2``. Signs, decimal points, exponents
    and whitespace are refused: a duration is never a float.
    """
    if not isinstance(text, str):
        raise TypeError("a duration is written as text, not as a number")
    match = _DURATION.fullmatch(text)
    if match is None:
        raise DurationError(
            f"duration {text!r} is not a nonnegative rational written as 'n' or 'n/d'"
        )
    try:
        numerator = int(match.group(1))
        denominator = int(match.group(2) or "1")
    except ValueError:
        raise DurationError("duration has too many digits") from None
    if denominator == 0:
        raise DurationError(f"duration {text!r} has denominator zero")
    return Fraction(numerator, denominator)


def format_duration(duration: Fraction) -> str:
    """Canonical text of a duration: ``"n"`` for integers, else ``"n/d"`` reduced."""
    if duration < 0:
        raise DurationError("a duration is nonnegative")
    if duration.denominator == 1:
        return str(duration.numerator)
    return f"{duration.numerator}/{duration.denominator}"


def timebase_for(durations: Iterable[Fraction], *, base: int = DEFAULT_TIMEBASE) -> int:
    """Extend ``base`` to the LCM of ``base`` and the denominators of ``durations``."""
    if base < 1:
        raise DurationError("the timebase must be a positive number of ticks")
    result = base
    for duration in durations:
        result = math.lcm(result, duration.denominator)
    return result


@dataclass(frozen=True)
class Rounded:
    """A duration converted to ticks, with the reported and rounded values.

    `reported` is what the author declared. `rounded` is the value the run actually
    uses, `ticks / timebase` seconds. They are equal exactly when `exact` holds.
    """

    reported: Fraction
    ticks: int
    timebase: int

    @property
    def rounded(self) -> Fraction:
        return Fraction(self.ticks, self.timebase)

    @property
    def exact(self) -> bool:
        return self.rounded == self.reported


def to_ticks(duration: Fraction, timebase: int) -> Rounded:
    """Convert a duration to integer ticks, rounding up to the next tick (S4 4.2 item 3)."""
    if duration < 0:
        raise DurationError("a duration is nonnegative")
    if timebase < 1:
        raise DurationError("the timebase must be a positive number of ticks")
    ticks = math.ceil(duration * timebase)
    if ticks >= TICK_LIMIT:
        raise DurationError(
            f"{format_duration(duration)} s is {ticks} ticks at timebase {timebase},"
            " beyond the 64-bit tick range"
        )
    return Rounded(reported=duration, ticks=ticks, timebase=timebase)


def tick_range_seconds(timebase: int) -> Fraction:
    """Length of the representable time range, 2^64 / R seconds."""
    return Fraction(TICK_LIMIT, timebase)


@dataclass(frozen=True)
class TimebaseRefusal:
    """A planning refusal with the stopped/why/fix fields of S6 6.6."""

    stopped: str
    why: str
    fix: str


def check_tick_range(timebase: int, end: Fraction | None) -> TimebaseRefusal | None:
    """Refuse an R whose tick range is shorter than the end time (or a year).

    Applies only when R was not given explicitly; see `plan_timebase`.
    """
    needed = YEAR_SECONDS if end is None else end
    available = tick_range_seconds(timebase)
    if available >= needed:
        return None
    what = "the logical end time" if end is not None else "one year"
    whole = available.numerator // available.denominator
    return TimebaseRefusal(
        stopped=f"timebase {timebase} ticks per second",
        why=(
            f"its tick range is 2^64/{timebase} s (about {whole} s),"
            f" shorter than {what} ({format_duration(needed)} s)"
        ),
        fix=(
            f"shorten the logical end time to at most {format_duration(available)} s,"
            " reduce the denominators of the declared durations, or set the timebase"
            " explicitly in the run spec"
        ),
    )


def plan_timebase(
    durations: Iterable[Fraction],
    *,
    end: Fraction | None = None,
    explicit: int | None = None,
) -> int | TimebaseRefusal:
    """Compute the run's timebase R (S4 4.2, S6 6.2 item 3).

    R is `explicit` when given, with no range check. Otherwise R is 10^9 extended by
    the LCM of the denominators of `durations` and of `end`, and it is refused when
    its tick range does not cover `end`, or one year when `end` is None.
    """
    if explicit is not None:
        if explicit < 1:
            return TimebaseRefusal(
                stopped=f"explicit timebase {explicit}",
                why="the timebase is a positive number of ticks per second",
                fix="set the timebase to a positive integer, or leave it unset",
            )
        return explicit
    declared = list(durations)
    if end is not None:
        declared.append(end)
    timebase = timebase_for(declared)
    refusal = check_tick_range(timebase, end)
    return timebase if refusal is None else refusal
