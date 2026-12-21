"""Positions: logical time in ticks plus a microstep (spec S4 4.1, 4.4.1, 4.6.1)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, order=True, slots=True)
class Position:
    """A pair (t, m) of a time in ticks and a microstep m >= 0.

    Positions are totally ordered lexicographically: by time, then by microstep.
    """

    t_ticks: int
    microstep: int = 0

    def __post_init__(self) -> None:
        if self.t_ticks < 0 or self.microstep < 0:
            raise ValueError("a position has a nonnegative time and microstep")


def after(position: Position) -> Position:
    """The next microstep at the same time: (t, m + 1)."""
    return Position(position.t_ticks, position.microstep + 1)


def lower_bound(position: Position, floor_ticks: int) -> Position:
    """`lb(x)` of S4 4.4.1 for an item at `position` with floor `floor_ticks`.

    (t, m + 1) when the floor equals t, and (f, 0) when the floor is later.
    """
    if floor_ticks < position.t_ticks:
        raise ValueError("a floor is never earlier than the item's own time")
    if floor_ticks == position.t_ticks:
        return after(position)
    return Position(floor_ticks, 0)


def out(position: Position, lookahead_ticks: int) -> Position:
    """The earliest position at which an input at `position` lets its receiver emit.

    The input has floor t + L, so this is `lower_bound(position, t + L)`: (t, m + 1)
    for L = 0 and (t + L, 0) for L > 0 (S4 4.6.1, "lb_k(a)").
    """
    if lookahead_ticks < 0:
        raise ValueError("a lookahead is nonnegative")
    return lower_bound(position, position.t_ticks + lookahead_ticks)
