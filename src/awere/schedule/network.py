"""Network time: the charge of a call's network requests (spec S4 4.5.6).

Pure and exact. The framework hands the scheduler one number per call, the charge in
ticks, and journals it in `run.committed`; replay, restore and catch-up read it back
and never measure again (4.5.6 item 7). This module computes that number from the
call's settled exchanges, as the mediator records them (S7B 7B.4):

- a transient exchange on a `declared` route costs nothing; every other delivered
  reply costs its exact duration D, also when served from a recording (4.5.6);
- an exchange on a `measured` route costs its wall interval, on the mediator's
  monotonic clock when live and its original interval when served again. Intervals
  are grouped by source execution, the live ones forming one group, and each group
  costs the length of the union of its intervals (item 3).

C = M + T is rounded up to the tick grid once per call. A measured component takes
`measured` routes only, and its live requests already lie inside its measured
duration d, so its call is charged R, T without the live group (4.8 item 3).

**The in-call clock** (4.5.7). A request tagged with its task and a
sequence number (S9 9.6.8) is charged by the task's clock instead: each task's clock starts at the
batch time, a request is sent at its task's clock, it arrives its duration later (a
`declared` duration, or the length of its interval), and taking its reply moves the
task's clock to that arrival. The tagged requests cost the latest task clock, the
critical path, or the latest arrival of a reply never taken if that is later, and
the untagged ones of the same call add their charge above.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, cast

from awere.base.duration import format_duration, parse_duration

NANOSECONDS = 1_000_000_000
"""Monotonic clock units per second."""


@dataclass(frozen=True, slots=True)
class Exchange:
    """One settled request of a call, as its charge sees it.

    `duration` is the exact duration of a `declared` route, in seconds. `wall` is the
    interval of a `measured` route, start and end in nanoseconds of a monotonic clock;
    `source` is the execution that first received the reply, None for a live one.
    Exactly one of `duration` and `wall` is set. An exchange that costs nothing (a name
    without a route, a route with target `deny`, a transient declared exchange) is
    not listed.
    """

    duration: Fraction | None = None
    wall: tuple[int, int] | None = None
    source: str | None = None
    task: str | None = None
    """The task of a tagged request (4.5.7); None for an untagged one."""
    sent: int = 0
    """The sequence number of its send within the task."""
    taken: int | None = None
    """The sequence number of the take of its reply; None when it was not taken."""

    def __post_init__(self) -> None:
        if (self.duration is None) == (self.wall is None):
            raise ValueError("an exchange has a declared duration or a wall interval")
        if self.duration is not None and self.duration < 0:
            raise ValueError("a declared duration is nonnegative")
        if self.wall is not None and self.wall[1] < self.wall[0]:
            raise ValueError("a wall interval ends at or after its start")
        if self.duration is not None and self.source is not None:
            raise ValueError("a declared exchange has no source execution")
        if self.task is not None and (
            self.sent < 1 or (self.taken is not None and self.taken <= self.sent)
        ):
            raise ValueError("a tagged request is sent at 1 or later and taken after")

    @property
    def length(self) -> Fraction:
        """How long the request takes: its declared duration, or its interval."""
        if self.duration is not None:
            return self.duration
        assert self.wall is not None
        return Fraction(self.wall[1] - self.wall[0], NANOSECONDS)


def settled_duration(text: object) -> Fraction:
    """A settlement's `{duration}`: canonical Duration text, `n` or reduced `n/d`
    (S7B 7B.4, S6A A.2).

    Raises:
        ValueError: `text` is not a canonical duration.
    """
    value = parse_duration(cast(str, text))
    if format_duration(value) != text:
        raise ValueError(f"duration {text!r} is not in its canonical form")
    return value


def cost_of(payload: Mapping[str, object]) -> Exchange | None:
    """What a journaled settlement adds to its call: its `charge` and, for a tagged
    request, its task and sequence numbers (S4 4.5.7)."""
    found = payload.get("charge")
    if not isinstance(found, Mapping):
        return None
    task = payload.get("task")
    tag: dict[str, Any] = {}
    if isinstance(task, Mapping):
        taken = task.get("taken")
        tag = {
            "task": str(task["id"]),
            "sent": int(cast(int, task["sent"])),
            "taken": None if taken is None else int(cast(int, taken)),
        }
    if "duration" in found:
        return Exchange(duration=settled_duration(found["duration"]), **tag)
    wall = cast(list[int], found["interval"])
    origin = payload.get("source_execution")
    return Exchange(
        wall=(int(wall[0]), int(wall[1])),
        source=None if origin is None else str(origin),
        **tag,
    )


def union_length(intervals: Iterable[tuple[int, int]]) -> int:
    """The length of the union of closed intervals."""
    total = 0
    reach: int | None = None
    for start, end in sorted(intervals):
        if reach is None or start > reach:
            total += end - start
            reach = end
        elif end > reach:
            total += end - reach
            reach = end
    return total


def _ticks(seconds: Fraction, timebase: int) -> int:
    """`seconds` in ticks, rounded up (S4 4.2 item 3)."""
    return -(-seconds.numerator * timebase // seconds.denominator)


def measured_time(exchanges: Sequence[Exchange], *, live: bool = True) -> Fraction:
    """T of S4 4.5.6 item 3 in seconds; without the live group when `live` is false."""
    groups: dict[str | None, list[tuple[int, int]]] = {}
    for exchange in exchanges:
        if exchange.wall is not None and (live or exchange.source is not None):
            groups.setdefault(exchange.source, []).append(exchange.wall)
    return Fraction(
        sum(union_length(intervals) for intervals in groups.values()), NANOSECONDS
    )


def critical_path(exchanges: Iterable[Exchange]) -> Fraction:
    """The latest task clock of the tagged requests, in seconds after the batch time
    (S4 4.5.7). Within a task, sends and takes run in the order of their sequence
    numbers; a request whose reply was not taken moves no clock, but the call lasts
    at least until it arrives.

    Raises:
        ValueError: two events of one task share a sequence number.
    """
    events: dict[str, dict[int, tuple[bool, Exchange]]] = {}
    for exchange in exchanges:
        if exchange.task is None:
            continue
        task = events.setdefault(exchange.task, {})
        numbers = [exchange.sent] + ([] if exchange.taken is None else [exchange.taken])
        for number, taking in zip(numbers, (False, True), strict=False):
            if number in task:
                raise ValueError(
                    f"task {exchange.task} uses sequence number {number} twice"
                )
            task[number] = (taking, exchange)
    latest = Fraction(0)
    for task in events.values():
        clock = Fraction(0)
        sent: dict[int, Fraction] = {}
        for _, (taking, exchange) in sorted(task.items()):
            if taking:
                clock = max(clock, sent[id(exchange)] + exchange.length)
            else:
                sent[id(exchange)] = clock
                if exchange.taken is None:  # never taken: it still arrives
                    latest = max(latest, clock + exchange.length)
        latest = max(latest, clock)
    return latest


def charge(exchanges: Sequence[Exchange], timebase: int) -> int:
    """C of a declared-duration call, in ticks, rounded up once: the critical path of
    its tagged requests, plus M + T of its untagged ones."""
    untagged = [e for e in exchanges if e.task is None]
    declared = sum(
        (e.duration for e in untagged if e.duration is not None), Fraction(0)
    )
    return _ticks(
        critical_path(exchanges) + declared + measured_time(untagged), timebase
    )


def recorded_charge(exchanges: Sequence[Exchange], timebase: int) -> int:
    """R of a measured component's call (S4 4.8 item 3), in ticks, rounded up.

    Raises:
        ValueError: for an exchange on a `declared` route, which planning refuses on a
            measured component (`route_time_unprovable`).
    """
    if any(e.duration is not None for e in exchanges):
        raise ValueError("a measured component takes measured routes only")
    return _ticks(measured_time(exchanges, live=False), timebase)
