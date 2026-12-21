"""The randomized check of network time, against the real scheduler (S4 4.5.6, 4.6.4).

Random graphs of two to four
components, with lookaheads, sampled receivers, measured components and instances with
routes, run under random wall orders: calls, completions and wall time of measured
calls interleave at random. Each call of an instance with routes makes `declared` and
`measured` requests through the network double, so its charge makes it busy.

Each run checks four invariants.

- I1: one trajectory under every wall order;
- I2: a call in flight never publishes a start after an output it then makes;
- I3: no input takes effect before its receiver's τ or the bound of its call in
  flight (the engine's own soundness assertion, S4 4.6.4);
- I4: progress: without a call in flight, something is callable or the run ends.

Two negative controls deliberately violate these invariants to check that the test detects them.
"""

from __future__ import annotations

import hashlib
import random
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction

import pytest

from awere.logical_time.position import Position
from awere.schedule.engine import Scheduler
from awere.schedule.model import (
    CallRequest,
    ComponentDecl,
    Connection,
    DurationSource,
    EarlyInput,
    InputView,
    Output,
    SchedulerInvariantError,
    ScheduleSpec,
    TimerSet,
    TimerView,
)
from awere.schedule.network import Exchange
from tests.support.schedule_harness import (
    Executor,
    Reaction,
    Sdk,
    Step,
    start,
    summary,
)

CONFIGS = 300
ORDERS = 6


def _h(*parts: object) -> int:
    return int.from_bytes(hashlib.sha256(repr(parts).encode()).digest()[:8], "big")


@dataclass(frozen=True)
class Config:
    """The spike's `Cfg`: a random graph and its declarations."""

    seed: int
    lookahead: tuple[int, ...]
    sampled: tuple[int | None, ...]
    measured: tuple[bool, ...]
    routed: tuple[bool, ...]
    edges: tuple[tuple[int, int], ...]
    horizon: int

    @classmethod
    def random(cls, seed: int) -> Config:
        r = random.Random(seed)
        n = r.choice((2, 3, 4))
        lookahead = tuple(r.choice((0, 0, 1, 2)) for _ in range(n))
        sampled = tuple(r.choice((None, None, None, 2, 3)) for _ in range(n))
        measured = tuple(r.random() < 0.3 for _ in range(n))
        routed = tuple(r.random() < 0.7 for _ in range(n))
        edges = []
        for i in range(n):
            edges.append((i, (i + 1) % n))
            for j in range(n):
                if j != i and (i, j) not in edges and r.random() < 0.3:
                    edges.append((i, j))
        return cls(
            seed, lookahead, sampled, measured, routed, tuple(edges), r.choice((20, 40))
        )

    def spec(self) -> ScheduleSpec:
        return ScheduleSpec(
            instances=tuple(
                ComponentDecl(
                    name=f"c{i}",
                    lookahead=self.lookahead[i],
                    duration=DurationSource.MEASURED
                    if self.measured[i]
                    else DurationSource.DECLARED,
                    sampled=self.sampled[i],
                    routes=self.routed[i],
                )
                for i in range(len(self.lookahead))
            ),
            connections=tuple(
                Connection(f"c{i}", "out", f"c{j}", "in") for i, j in self.edges
            ),
            end_time=self.horizon,
        )


@dataclass
class Behaviour:
    """The spike's `behave`: deterministic in the state and the batch."""

    config: Config
    index: int

    def __call__(
        self,
        state: object,
        t: int,
        timers: tuple[TimerView, ...],
        inputs: tuple[InputView, ...],
    ) -> tuple[object, Reaction]:
        c, j = self.config, self.index
        count = state if isinstance(state, int) else 0
        key = _h(c.seed, j, count, t, sorted(repr(i.value) for i in inputs))
        emit = key % 3 != 0
        delay = (key >> 8) % 5 + 1 if (key >> 16) % 2 else None
        if delay is not None:
            # A timer at least L later keeps its own time as its floor (4.4.1).
            delay = max(delay, c.lookahead[j])
        payload = f"c{j}.{count}"
        network: list[Exchange] = []
        if c.routed[j] and c.measured[j]:
            # R: a reply served again from a source execution (4.8 item 3).
            recorded = (0, 0, 2)[(key >> 40) % 3]
            if recorded:
                network.append(Exchange(wall=(0, recorded * 10**8), source="earlier"))
        elif c.routed[j]:
            declared = (0, 0, 1, 3, 7)[(key >> 24) % 5]
            network.append(Exchange(duration=Fraction(declared, 10)))
            if (key >> 44) % 4 == 0:
                network.append(Exchange(wall=(0, ((key >> 48) % 3) * 10**8)))
        timers_set = (
            ()
            if delay is None or t + delay >= c.horizon
            else (TimerSet(f"t{count}", t + delay),)
        )
        outputs = (Output("out", payload),) if emit else ()
        immediate = c.lookahead[j] == 0 or bool(timers) or c.measured[j]
        if outputs and not immediate:
            # Below the floor at the batch time: a step at the floor (4.4.1).
            step = Step(t + c.lookahead[j], outputs)
            return count + 1, Reaction(
                timers=timers_set, step=step, network=tuple(network)
            )
        return count + 1, Reaction(
            outputs=outputs, timers=timers_set, network=tuple(network)
        )


def _duration(config: Config) -> Callable[[str, CallRequest], int]:
    def measured(name: str, request: CallRequest) -> int:
        key = _h(
            config.seed, name, request.execution, [i.value for i in request.inputs]
        )
        return (1, 2, 4, 9)[key % 4]

    return measured


def _executor(config: Config) -> Executor:
    components = {
        f"c{i}": Sdk(Behaviour(config, i), initial=[TimerSet("start", 0)])
        for i in range(len(config.lookahead))
    }
    return start(config.spec(), components, measured_duration=_duration(config))


def run(config: Config, seed: int | None) -> dict[str, object]:
    """One run; with a seed, calls, completions and wall time interleave at random,
    as in the spike, and I2 and I4 are checked on the way."""
    executor = _executor(config)
    scheduler = executor.scheduler
    rng = random.Random(seed)
    published: dict[str, list[Position]] = {}
    for _ in range(200_000):
        executor.settle()
        if scheduler.end is not None:
            assert not executor.violations, executor.violations
            return summary(executor)
        ready = [
            n for n in scheduler.callable(executor.elapsed) if n not in executor.flights
        ]
        view = scheduler.view(executor.elapsed)
        for name in executor.flights:
            start_position = view.nodes[name].start
            assert start_position is not None
            published.setdefault(name, []).append(start_position)
        moves: list[tuple[str, str]] = [("call", n) for n in ready]
        moves += [("finish", n) for n in executor.flights]
        moves += [
            ("wall", n)
            for n in executor.elapsed
            if executor.elapsed[n] < executor.call_duration[n]
        ]
        # I4: nothing callable and nothing in flight only once the run has ended.
        assert moves, ("I4", config.seed, seed)
        kind, name = moves[0] if seed is None else rng.choice(moves)
        if kind == "call":
            published.pop(name, None)
            executor.call(name)
        elif kind == "wall":
            executor.elapsed[name] += 1
        else:
            before = len(scheduler.journal.outputs)
            executor.complete(name)
            for record in scheduler.journal.outputs[before:]:
                for start_position in published.pop(name, []):
                    # I2: what the call published stays at or below its outputs.
                    assert start_position <= record.position, (
                        "I2",
                        config.seed,
                        seed,
                        name,
                        start_position,
                        record.position,
                    )
    raise AssertionError("the run did not end")


def test_one_trajectory_under_every_wall_order() -> None:
    charged = busy_inputs = 0
    for seed in range(CONFIGS):
        config = Config.random(seed)
        reference = run(config, None)
        for order in range(ORDERS):
            assert run(config, 1000 * seed + order) == reference, ("I1", seed, order)
        executor = _executor(config)
        _drive_sequential(executor)
        charged += sum(1 for c in executor.network.charged.values() if c)
        busy_inputs += sum(
            1
            for b in executor.journal().batches
            for i in b.inputs
            if i.effective > i.origin
        )
    # The configurations exercise charged calls and inputs deferred by them.
    assert charged > CONFIGS and busy_inputs > CONFIGS, (charged, busy_inputs)


def _drive_sequential(executor: Executor) -> None:
    scheduler = executor.scheduler
    while True:
        executor.settle()
        if scheduler.end is not None:
            return
        if executor.flights:
            executor.complete(next(iter(executor.flights)))
            continue
        ready = scheduler.callable(executor.elapsed)
        assert ready
        executor.call(ready[0])


def _caught(configs: range) -> int:
    caught = 0
    for seed in configs:
        config = Config.random(seed)
        config = Config(
            seed,
            config.lookahead,
            config.sampled,
            (False,) * len(config.lookahead),
            (True,) * len(config.lookahead),
            config.edges,
            config.horizon,
        )
        try:
            reference = run(config, None)
            if any(run(config, 1000 * seed + k) != reference for k in range(ORDERS)):
                caught += 1
        except (AssertionError, SchedulerInvariantError, EarlyInput):
            caught += 1
    return caught


def test_publishing_beyond_the_batch_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control `publish_high`: a call with routes in flight that publishes
    more than lb of its batch lets a receiver run past an input."""
    original = Scheduler._start

    def high(self: Scheduler, component, elapsed):  # type: ignore[no-untyped-def]
        value = original(self, component, elapsed)
        flight = component.flight
        if flight is not None and flight.batch is not None and component.decl.routes:
            high = Position(flight.batch.t_ticks + 4, 0)
            return high if value is None else max(value, high)
        return value

    monkeypatch.setattr(Scheduler, "_start", high)
    assert _caught(range(80)) >= 10


def test_a_stamp_beyond_the_charge_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control `r_plus_c`: a charged end that depends on wall order (here,
    on the order of commits) gives different trajectories."""
    original = Scheduler.accept
    commits = [0]

    def jitter(self: Scheduler, name, result, *, measured_duration=None, charge=0):  # type: ignore[no-untyped-def]
        commits[0] += 1
        if charge and not result.outputs:
            charge += commits[0] % 3
        return original(
            self, name, result, measured_duration=measured_duration, charge=charge
        )

    monkeypatch.setattr(Scheduler, "accept", jitter)
    assert _caught(range(80)) >= 10
