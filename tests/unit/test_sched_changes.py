"""Check the change rules of S4 4.11.3 against the scheduler's assertions.

From random on-demand cuts (mixed-time states) of random relay graphs, a random
injection (target, time) is checked:

- an admissible injection, applied and run to the end, never trips the engine's
  soundness assertions;
- a refused one, forced at its position, trips them (an input before τ, a
  sender past a run-ending component's end), unless the run ends first at that
  very end;
- the refusal's earliest acceptable time is admissible, and one tick earlier is
  not.

The relays react at once (L = 0) on every output, and the one run-ending sink
ends on the first injected value, so the computed terms are reached exactly.
"""

from __future__ import annotations

import random

from awere.schedule.changes import check_injection
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    EarlyInput,
    End,
    InputView,
    Output,
    SchedulerInvariantError,
    ScheduleSpec,
    SeededShuffle,
    TimerSet,
    TimerView,
)
from tests.support.schedule_harness import Executor, Reaction, Sdk, drive, start

SEEDS = 300


def _relay(horizon: int, end_on_injection: bool):
    def behaviour(
        state: object,
        t: int,
        timers: tuple[TimerView, ...],
        inputs: tuple[InputView, ...],
    ) -> tuple[object, Reaction]:
        count = state if isinstance(state, int) else 0
        if end_on_injection and any(str(i.value).startswith("inj") for i in inputs):
            return count + 1, Reaction(end=End("halted", "injected"))
        outputs = tuple(Output("out", i.value) for i in inputs)
        new: tuple[TimerSet, ...] = ()
        if timers:
            outputs += (Output("out", f"tick{count}"),)
            if t + 3 < horizon:
                new = (TimerSet("tick", t + 1 + count % 3),)
        return count + 1, Reaction(outputs=outputs, timers=new)

    return behaviour


def _scenario(seed: int) -> tuple[ScheduleSpec, Executor]:
    rng = random.Random(seed)
    n = rng.randint(3, 6)
    names = [f"c{i}" for i in range(n)]
    edges = [
        (a, b)
        for i, a in enumerate(names)
        for b in names[i + 1 :]
        if rng.random() < 0.5
    ]
    sinks = [b for b in names if not any(a == b for a, _ in edges)]
    monitor = rng.choice(sinks)
    horizon = rng.randint(10, 25)
    spec = ScheduleSpec(
        instances=tuple(
            ComponentDecl(
                name,
                sampled=rng.choice([None, None, 2, 3]),
                run_ending=name == monitor,
            )
            for name in names
        ),
        connections=tuple(Connection(a, "out", b, "in") for a, b in edges),
        same_instant_order=SeededShuffle(seed),
        end_time=horizon + 60,
    )
    components = {
        name: Sdk(
            _relay(horizon, name == monitor),
            initial=[TimerSet("tick", rng.randrange(4))] if rng.random() < 0.6 else [],
        )
        for name in names
    }
    return spec, start(spec, components)


def _advance(executor: Executor, steps: int, seed: int) -> None:
    """Run some steps in a random order, then let the calls in flight finish."""
    try:
        drive(executor, seed=seed, max_steps=steps)
    except AssertionError as error:
        assert "max_steps" in str(error)
    while executor.flights:
        executor.complete(next(iter(executor.flights)))
    executor.settle()


def test_change_check_matches_the_engine() -> None:
    admitted = refused = tripped = 0
    for seed in range(SEEDS):
        rng = random.Random(seed)
        spec, executor = _scenario(seed)
        _advance(executor, rng.randint(2, 40), seed)
        scheduler = executor.scheduler
        if scheduler.end is not None:
            continue
        live = [n for n in scheduler.components if n in scheduler.view().nodes]
        target = rng.choice(live)
        cut = scheduler.cut_state()
        latest = max(scheduler.tau(n).t_ticks for n in scheduler.components)
        time = rng.randint(0, latest + 2)
        outcome = check_injection(cut, target, time)
        if outcome.admissible:
            admitted += 1
            assert outcome.earliest_time is None
            scheduler.inject(target, "in", outcome.position, "inj")
            drive(executor, seed=seed)
            continue
        refused += 1
        earliest = outcome.earliest_time
        assert earliest is not None and earliest > time
        assert check_injection(cut, target, earliest).admissible
        assert not check_injection(cut, target, earliest - 1).admissible
        first = min(c.position for c in outcome.conflicts)
        try:
            scheduler.inject(target, "in", outcome.position, "inj", check=False)
            drive(executor, seed=seed)
        except (SchedulerInvariantError, EarlyInput):
            tripped += 1
            continue
        # Not tripped: the run must have ended first, at the monitor's end.
        end = scheduler.end
        assert end is not None and end.condition == "end", (seed, outcome)
        assert end.position is not None and end.position <= first, (seed, outcome)
    assert admitted >= 20 and refused >= 20, (admitted, refused)
    assert tripped >= refused // 2, (tripped, refused)
