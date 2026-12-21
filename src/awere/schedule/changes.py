"""The check of changes applied to a checkpoint state (S4 4.11.3).

A derive may inject an input or give a pending input a new position. The change
becomes an item of its target at a position q and is admissible only if no term
of any safe time that starts from it lies before that component's τ. Everything
here is a pure function of a `CutState`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from awere.logical_time.position import Position, after
from awere.schedule.safetime import (
    GraphView,
    Pos,
    arrival_at,
    before,
    earliest,
    emission_bounds,
    item_lower_bound,
    sample,
)


@dataclass(frozen=True, slots=True)
class CutState:
    """A cut as the check sees it: the graph, each τ and the used microsteps.

    `used` maps a time to the largest microstep already used at it in the cut.
    """

    view: GraphView
    tau: Mapping[str, Position]
    used: Mapping[int, int]


@dataclass(frozen=True, slots=True)
class Conflict:
    """One term that starts from the change and lies before a τ."""

    component: str
    term: str
    position: Position
    tau: Position


@dataclass(frozen=True, slots=True)
class ChangeCheck:
    """The outcome: admissible, or refused with the earliest acceptable time."""

    target: str
    position: Position
    conflicts: tuple[Conflict, ...]
    earliest_time: int | None = None

    @property
    def admissible(self) -> bool:
        return not self.conflicts


def place(cut: CutState, time: int) -> Position:
    """Place an injection at `time` after every microstep used there (4.11.3 item 1)."""
    used = cut.used.get(time)
    return Position(time, 0 if used is None else used + 1)


def conflicts(cut: CutState, target: str, position: Position) -> tuple[Conflict, ...]:
    """Every term starting from an item of `target` at `position` that precedes a τ."""
    view = cut.view
    node = view.nodes[target]
    found: list[Conflict] = []
    tau_target = cut.tau[target]
    # The change takes effect at the target's effective position (4.9).
    position = sample(node.sampled, position)
    if position < tau_target:
        found.append(Conflict(target, "target", position, tau_target))
    source = {target: item_lower_bound(position, position.t_ticks + node.lookahead)}
    emissions = emission_bounds(view, sources=source)
    # Paths of 4.6.1 into every other component.
    for name in sorted(view.nodes):
        if name == target:
            continue
        reached = arrival_at(view, name, emissions)
        if before(reached, cut.tau[name]):
            assert reached is not None
            found.append(Conflict(name, "path", reached, cut.tau[name]))
    # X (4.12.2): an effect on a run-ending r counts for every sender of r, over
    # the paths into r that do not start at that sender.
    for r in sorted(view.nodes):
        if not view.nodes[r].run_ending:
            continue
        reaching: Pos = None
        if r != target:
            bounds = emission_bounds(view, excluded=(r,), sources=source)
            reaching = arrival_at(view, r, bounds)
        for sender in view.senders_of(r):
            if sender == r:
                continue
            paths = reaching if sender != target else None
            activation = earliest(position if r == target else None, paths)
            if activation is None:
                continue
            end = after(activation)
            if end < cut.tau[sender]:
                found.append(Conflict(sender, "run_end", end, cut.tau[sender]))
    # The removal term of 4.6.3.
    for member, requesters in sorted(view.removers.items()):
        if member == target or member not in view.nodes:
            continue
        bounds = emission_bounds(view, excluded=(member,), sources=source)
        request = earliest(*(bounds.get(q) for q in requesters))
        if request is None:
            continue
        removal = after(request)
        if removal < cut.tau[member]:
            found.append(Conflict(member, "removal", removal, cut.tau[member]))
    return tuple(found)


def check_change(cut: CutState, target: str, position: Position) -> ChangeCheck:
    """Check a change that becomes an item of `target` at `position`.

    A refusal names the earliest acceptable time: the least time t >= the
    requested time at which the change, placed by `place`, is admissible.
    """
    found = conflicts(cut, target, position)
    if not found:
        return ChangeCheck(target, position, ())
    latest = max(position.t_ticks, *(tau.t_ticks for tau in cut.tau.values()))
    low, high = position.t_ticks, latest
    if conflicts(cut, target, place(cut, high)):
        # Not expected: a change after every τ, after every used microstep, passes.
        return ChangeCheck(target, position, found, None)
    while low < high:
        middle = (low + high) // 2
        if conflicts(cut, target, place(cut, middle)):
            low = middle + 1
        else:
            high = middle
    return ChangeCheck(target, position, found, low)


def check_injection(cut: CutState, target: str, time: int) -> ChangeCheck:
    """Place an injection at `time` and check it (4.11.3)."""
    return check_change(cut, target, place(cut, time))
