"""How a call's activity becomes a result: the Python handler rules in docs/reference/api/components.md.
S2 2.5 and S4 4.5.3 give the component duties.

Pure and in ticks. The author's handlers leave a `Reaction`: outputs and an end that
happen now, timers, cancels, and `Step`s, which are activity at a later time. The
planner decides what the call returns:

- Outputs or an end at the batch time end the call at once, with `t_end` the batch
  time (R3). Every later step becomes a completion timer.
- Without them, the earliest step happens inside the call only when it lies before
  the bound time and before every timer that the result sets; `t_end` is its
  time and the call returns at once. A step at or beyond the bound, or one that a
  timer precedes, becomes a completion timer, and so does every later step.
- When nothing happens, the call returns at the bound time (or at the batch time
  when there is no bound), or earlier if a timer of the result is due earlier.
- A timer set in the past is moved to the batch time, so it never precedes `t_end`.
- A measured component (`measured`) performs one atomic step: every step after the
  batch time becomes a completion timer, and its `t_end` is not sent (S4 4.8 item 8).

A step has no author code behind it: when its completion timer fires, the SDK emits
its stored outputs (or ends) without calling the component.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(frozen=True)
class PlannedOutput:
    """An output with its request bookkeeping already decided."""

    port: str
    value: object
    request_id: str | None = None
    reply_to: str | None = None
    receiver: str | None = None


@dataclass(frozen=True)
class PlannedEnd:
    outcome: str
    reason: str = ""


@dataclass(frozen=True)
class Step:
    """Activity at the absolute time `at` (ticks): outputs, or an end."""

    at: int
    outputs: tuple[PlannedOutput, ...] = ()
    end: PlannedEnd | None = None


@dataclass
class Reaction:
    """What the handlers of a batch asked for."""

    outputs: list[PlannedOutput] = field(default_factory=list)
    end: PlannedEnd | None = None
    timers: dict[str, int] = field(default_factory=dict)
    cancel: list[str] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)


@dataclass(frozen=True)
class Decision:
    t_end: int
    outputs: tuple[PlannedOutput, ...]
    end: PlannedEnd | None
    timers: dict[str, int]
    cancel: tuple[str, ...]
    deferred: dict[str, Step]
    """Completion timers, by id: the steps that did not happen inside this call."""


def plan(
    reaction: Reaction,
    *,
    t_b: int,
    bound: int | None,
    new_step_id: Callable[[], str],
    measured: bool = False,
) -> Decision:
    """Decide the result of a call at batch time `t_b` with bound time `bound`."""
    timers = {name: max(at, t_b) for name, at in reaction.timers.items()}
    steps = sorted(
        (replace_at(step, t_b) for step in reaction.steps), key=lambda step: step.at
    )
    deferred: dict[str, Step] = {}

    def defer(items: list[Step]) -> None:
        for step in items:
            step_id = new_step_id()
            deferred[step_id] = step
            timers[step_id] = step.at

    outputs = list(reaction.outputs)
    end = reaction.end
    # Steps due now are part of the batch time's activity.
    while steps and steps[0].at == t_b:
        step = steps.pop(0)
        outputs.extend(step.outputs)
        end = end or step.end
    if outputs or end is not None:
        if end is None:
            defer(steps)
        return _decision(t_b, outputs, end, timers, reaction.cancel, deferred)
    while steps:
        first = steps[0]
        earliest_timer = min(timers.values(), default=None)
        inside = (
            not measured
            and (bound is None or first.at < bound)
            and (earliest_timer is None or first.at < earliest_timer)
        )
        if not inside:
            defer(steps)
            break
        group = [steps.pop(0)]
        while steps and steps[0].at == first.at:
            group.append(steps.pop(0))
        outputs = [o for step in group for o in step.outputs]
        end = next((step.end for step in group if step.end is not None), None)
        if outputs or end is not None:
            if end is None:
                defer(steps)
            return _decision(first.at, outputs, end, timers, reaction.cancel, deferred)
    t_end = t_b if bound is None else bound
    if timers:
        t_end = min(t_end, min(timers.values()))
    return _decision(max(t_end, t_b), [], None, timers, reaction.cancel, deferred)


def replace_at(step: Step, floor: int) -> Step:
    """A step cannot happen before the batch time."""
    return step if step.at >= floor else Step(floor, step.outputs, step.end)


def _decision(
    t_end: int,
    outputs: list[PlannedOutput],
    end: PlannedEnd | None,
    timers: dict[str, int],
    cancel: list[str],
    deferred: dict[str, Step],
) -> Decision:
    # A timer never precedes t_end (S4 4.5.5 check 4).
    clamped = {name: max(at, t_end) for name, at in timers.items()}
    return Decision(t_end, tuple(outputs), end, clamped, tuple(cancel), deferred)
