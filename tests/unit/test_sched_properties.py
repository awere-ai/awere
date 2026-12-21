"""Property tests of the scheduling engine over seeded random scenarios.

The repository has no hypothesis dependency, so a seeded random driver generates
scenarios (graphs, lookaheads, sampling, run-ending monitors, limits, checkpoints,
injections, measured components, requests with `wake_on`, dynamic instances) and a
simulated executor runs each one many times with random dispatch and completion
orders, worker counts and legal bounds. The properties are:

- dispatch-order invariance: every run of a scenario has the same trajectory
  (S4 4.7.2 item 6);
- bound invariance: the trajectory does not depend on the bounds (S4 4.14);
- soundness: no input takes effect before its receiver's τ, or before the bound
  of its receiver's call in flight (S4 4.6.4; asserted by the engine on every
  delivery, and shown to fire when safe time is broken);
- progress: no deadlock without an end (S4 4.7.1; asserted by the driver).

Each family also runs with network time (`+net`): a random subset of the instances
and groups has routes, so it gets the tightest bound and no eager calls, and its
calls make `declared` and `measured` requests whose charge makes them busy (S4
4.5.6), through the network double of the harness.

Settings: SCENARIOS seeds per family, ORDERS random orders each.
"""

from __future__ import annotations

import hashlib
import random
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction

import pytest

import awere.schedule.engine as engine_module
from awere.logical_time.position import Position
from awere.schedule.engine import InstanceAdded
from awere.schedule.model import (
    INSTANCE,
    CallRequest,
    ComponentDecl,
    Connection,
    DurationSource,
    DynamicGroup,
    EarlyInput,
    End,
    Injection,
    InputView,
    Output,
    PortKind,
    Priority,
    SameInstantOrder,
    SchedulerInvariantError,
    ScheduleSpec,
    SeededShuffle,
    TimerSet,
    TimerView,
    ViolationKind,
    WakeOn,
    WakeOnReplies,
    WakeOnTimers,
)
from awere.schedule.network import Exchange
from awere.schedule.policy import EagerPolicy, Threshold
from awere.schedule.records import Trajectory
from awere.schedule.safetime import GraphView, SafeTime
from tests.support.schedule_harness import (
    Component,
    Executor,
    Reaction,
    Sdk,
    Sloppy,
    Step,
    drive,
    start,
    summary,
)

SCENARIOS = 120
ORDERS = 5


def _digest(*parts: object) -> int:
    return int.from_bytes(hashlib.sha256(repr(parts).encode()).digest()[:8], "big")


@dataclass
class RandomBehaviour:
    """A deterministic behaviour driven by a hash of everything it has seen.

    It obeys R1-R3: delayed activity is a step at least L after an input, and it
    emits at the batch time only with L = 0 or when one of its timers fired.
    """

    name: str
    lookahead: int
    ports: tuple[str, ...]
    horizon: int
    end_chance: float
    atomic: bool = False
    """A measured component performs one atomic step per call (S4 4.8)."""

    def __call__(
        self,
        state: object,
        t: int,
        timers: tuple[TimerView, ...],
        inputs: tuple[InputView, ...],
    ) -> tuple[object, Reaction]:
        count = state if isinstance(state, int) else 0
        seen = [(i.sender, i.value, i.reply_to) for i in inputs]
        rng = random.Random(_digest(self.name, count, t, seen, [x.id for x in timers]))
        outputs: list[Output] = []
        if self.ports:
            for k in range(rng.choice([0, 1, 1, 2])):
                port = rng.choice(self.ports)
                outputs.append(Output(port, f"{self.name}.{count}.{k}"))
        timers_set: list[TimerSet] = []
        if rng.random() < 0.45:
            at = t + max(self.lookahead, 1) + rng.randrange(6)
            if at < self.horizon:
                timers_set.append(TimerSet(f"t{count}", at))
        end = (
            End("done", f"{self.name}.{count}")
            if rng.random() < self.end_chance
            else None
        )
        immediate = self.lookahead == 0 or bool(timers) or self.atomic
        if outputs and not self.atomic and (not immediate or rng.random() < 0.4):
            delay = self.lookahead + rng.choice([0, 1, 3])
            then = None
            if rng.random() < 0.3:
                then = Step(
                    t + delay + rng.choice([0, 2]), (Output(outputs[0].port, "then"),)
                )
            step = Step(t + delay, tuple(outputs), end=end, then=then)
            return count + 1, Reaction(timers=tuple(timers_set), step=step)
        return count + 1, Reaction(
            outputs=tuple(outputs), timers=tuple(timers_set), end=end
        )


def _order(rng: random.Random, names: list[str]) -> SameInstantOrder:
    if rng.random() < 0.3:
        listed = tuple(rng.sample(names, rng.randint(0, len(names))))
        return Priority(listed, rng.randrange(2**32))
    return SeededShuffle(rng.randrange(2**64))


@dataclass
class Scenario:
    spec: ScheduleSpec
    make: Callable[[], dict[str, Component]]
    groups: dict[str, Callable[[InstanceAdded], Component]]
    durations: dict[str, list[int]]
    measured_duration: Callable[[str, CallRequest], int] | None = None


def _duration(name: str, request: CallRequest) -> int:
    """A measured duration that depends only on the call's batch (recorded d)."""
    return _digest(name, request.batch_position) % 5


def _extras(rng: random.Random, names: list[str], horizon: int, port: str):
    """Random checkpoints and planned injections."""
    checkpoints = tuple(sorted(rng.sample(range(horizon + 1), rng.choice([0, 1, 2]))))
    injections = tuple(
        Injection(
            Position(rng.randrange(horizon), rng.choice([0, 0, 1])),
            rng.choice(names),
            port,
            f"inject-{k}",
        )
        for k in range(rng.choice([0, 0, 1, 2]))
    )
    return checkpoints, injections


def graph_scenario(seed: int, names: Sequence[str] | None = None) -> Scenario:
    """Random components and connections with every scheduling declaration.

    `names` replaces the instance names (c0, c1, ...) and sets their number.
    """
    rng = random.Random(seed)
    n = rng.randint(2, 5)
    names = list(names) if names is not None else [f"c{i}" for i in range(n)]
    edges = [(a, b) for a in names for b in names if a != b and rng.random() < 0.4]
    receivers = {b for _, b in edges}
    horizon = rng.randint(12, 40)
    decls: list[ComponentDecl] = []
    measured = rng.choice(names) if rng.random() < 0.25 else None
    for name in names:
        decls.append(
            ComponentDecl(
                name=name,
                lookahead=rng.choice([0, 0, 0, 1, 2, 4]),
                duration=DurationSource.MEASURED
                if name == measured
                else DurationSource.DECLARED,
                sampled=rng.choice([2, 3, 5]) if rng.random() < 0.2 else None,
                run_ending=name in receivers and rng.random() < 0.2,
                max_messages=rng.randint(2, 8) if rng.random() < 0.1 else None,
                same_instant_order=_order(rng, names) if rng.random() < 0.25 else None,
            )
        )
    connections = tuple(Connection(a, "out", b, "in") for a, b in edges)
    injections = tuple(
        Injection(
            Position(rng.randrange(horizon), rng.choice([0, 0, 1])),
            rng.choice(names),
            "in",
            f"inject-{k}",
        )
        for k in range(rng.choice([0, 0, 1, 2]))
    )
    spec = ScheduleSpec(
        instances=tuple(decls),
        connections=connections,
        same_instant_order=_order(rng, names),
        end_time=horizon,
        checkpoints=tuple(sorted(rng.sample(range(horizon), rng.choice([0, 1, 2])))),
        injections=injections,
        max_messages=rng.randint(4, 40) if rng.random() < 0.3 else None,
        max_microsteps_per_instant=rng.randint(3, 9),
    )
    initial = {
        name: [
            TimerSet(f"i{k}", rng.randrange(8)) for k in range(rng.choice([0, 1, 2]))
        ]
        for name in names
    }
    if not any(initial.values()):
        initial[names[0]] = [TimerSet("i0", 0)]
    end_chance = rng.choice([0.0, 0.02, 0.08])
    durations = (
        {} if measured is None else {measured: [rng.randrange(6) for _ in range(400)]}
    )
    decl_by_name = {d.name: d for d in decls}

    def make() -> dict[str, Component]:
        return {
            name: Sdk(
                RandomBehaviour(
                    name,
                    decl_by_name[name].lookahead,
                    ("out",) if any(a == name for a, _ in edges) else (),
                    horizon,
                    end_chance,
                    atomic=name == measured,
                ),
                initial=initial[name],
            )
            for name in names
        }

    return Scenario(spec, make, {}, durations)


@dataclass
class Requester:
    """Asks a service, waits with `wake_on`, sometimes gives up on a timer."""

    horizon: int
    seed: int
    timers_wait: float = 0.0
    """The chance of waiting with `wake_on: timers` instead of for the reply."""

    def __call__(
        self,
        state: object,
        t: int,
        timers: tuple[TimerView, ...],
        inputs: tuple[InputView, ...],
    ) -> tuple[object, Reaction]:
        count = state if isinstance(state, int) else 0
        rng = random.Random(
            _digest(self.seed, count, t, [(i.value, i.reply_to) for i in inputs])
        )
        outputs = [Output("log", f"saw:{i.value}") for i in inputs]
        if any(x.id.startswith("ask") for x in timers) or (
            not timers and rng.random() < 0.2
        ):
            request = f"q{count}"
            outputs.append(Output("ask", f"question-{count}", request_id=request))
            timers_set = []
            if rng.random() < 0.5 and t + 2 < self.horizon:
                timers_set.append(TimerSet(f"give-up{count}", t + 2))
            if t + 3 < self.horizon:
                timers_set.append(TimerSet(f"ask{count}", t + 3 + rng.randrange(4)))
            wait: WakeOn = WakeOnReplies(frozenset({request}))
            if rng.random() < self.timers_wait and timers_set:
                wait = WakeOnTimers()
            return count + 1, Reaction(
                outputs=tuple(outputs),
                timers=tuple(timers_set),
                wake_on=wait,
            )
        give_up = any(x.id.startswith("give-up") for x in timers)
        return count + 1, Reaction(outputs=tuple(outputs), wake_on_any=give_up)


def request_scenario(seed: int) -> Scenario:
    """A requester with `wake_on`, a slow service and chattering senders."""
    rng = random.Random(seed)
    horizon = rng.randint(15, 30)
    chatter = [f"b{k}" for k in range(rng.randint(1, 2))]
    names = ["A", "S", "L", *chatter]
    measured_service = (
        DurationSource.MEASURED if rng.random() < 0.3 else DurationSource.DECLARED
    )
    timers_wait = rng.choice([0.0, 0.0, 0.5])
    checkpoints, injections = _extras(rng, ["A", "L"], horizon, "in")
    decls = [
        ComponentDecl("A", ports={"ask": PortKind.REQUEST}),
        ComponentDecl(
            "S",
            lookahead=rng.choice([0, 1]),
            ports={"answer": PortKind.REPLY},
            sampled=rng.choice([None, 2]),
            duration=measured_service,
        ),
        ComponentDecl("L"),
        *(ComponentDecl(b, lookahead=rng.choice([0, 1])) for b in chatter),
    ]
    connections = [
        Connection("A", "ask", "S", "req"),
        Connection("S", "answer", "A", "reply"),
        Connection("A", "log", "L", "in"),
        *(Connection(b, "out", "A", "in") for b in chatter),
    ]
    spec = ScheduleSpec(
        instances=tuple(decls),
        connections=tuple(connections),
        same_instant_order=_order(rng, names),
        end_time=horizon,
        max_microsteps_per_instant=12,
        checkpoints=checkpoints,
        injections=injections,
    )
    delay = rng.choice([1, 2, 4])

    def service(
        state: object,
        t: int,
        timers: tuple[TimerView, ...],
        inputs: tuple[InputView, ...],
    ) -> tuple[object, Reaction]:
        replies = tuple(
            Output("answer", f"re:{i.value}", reply_to=i.id) for i in inputs
        )
        if not replies:
            return state, Reaction()
        return state, Reaction(step=Step(t + max(delay, 1), replies))

    def make() -> dict[str, Component]:
        components: dict[str, Component] = {
            "A": Sdk(
                Requester(horizon, seed, timers_wait),
                initial=[TimerSet("ask-first", 0)],
            ),
            "S": Sdk(service),
            "L": Sdk(lambda s, t, timers, inputs: (s, Reaction())),
        }
        for b in chatter:
            components[b] = Sdk(
                RandomBehaviour(b, 0 if b == "b0" else 1, ("out",), horizon, 0.0),
                initial=[TimerSet("go", 1 if b == "b0" else 2)],
            )
        return components

    return Scenario(spec, make, {}, {}, _duration)


@dataclass
class World:
    """A manager of dynamic instances: adds and removes them, observes their acts."""

    horizon: int
    seed: int
    groups: tuple[str, ...] = ("agents",)
    request_ids: bool = False
    """Send `add` and `remove` as requests with a `request_id`, and hold the replies
    until the next timer batch (`wake_on: timers`), so that they wait in the state."""

    def __call__(
        self,
        state: object,
        t: int,
        timers: tuple[TimerView, ...],
        inputs: tuple[InputView, ...],
    ) -> tuple[object, Reaction]:
        count, instances = state if isinstance(state, tuple) else (0, ())
        instances = list(instances)
        rng = random.Random(
            _digest(self.seed, count, t, [(i.value, i.sender) for i in inputs])
        )
        outputs: list[Output] = []
        for item in inputs:
            value = item.value
            if isinstance(value, dict) and value.get("kind") == "added":
                instances.append(value["instance"])
            elif isinstance(value, dict) and value.get("kind") == "removed":
                instances.remove(value["instance"])
        timers_set: list[TimerSet] = []
        request_id = f"q{count}" if self.request_ids else None
        if timers:
            choice = rng.random()
            if choice < 0.5:
                group = rng.choice(self.groups)
                outputs.append(
                    Output(
                        "pop",
                        {"kind": "add", "group": group, "name": f"a{count}"},
                        request_id=request_id,
                    )
                )
            elif instances and choice < 0.8:
                outputs.append(
                    Output(
                        "pop",
                        {"kind": "remove", "instance": rng.choice(instances)},
                        request_id=request_id,
                    )
                )
            outputs.append(Output("obs", f"obs-{count}"))
            if t + 2 < self.horizon:
                timers_set.append(TimerSet("tick", t + 1 + rng.randrange(3)))
        holds = self.request_ids and any(o.port == "pop" for o in outputs)
        return (count + 1, tuple(instances)), Reaction(
            outputs=tuple(outputs),
            timers=tuple(timers_set),
            wake_on=WakeOnTimers() if holds else None,
        )


def population_scenario(seed: int, *, requests: bool = False) -> Scenario:
    """Worlds that add and remove instances of one or two groups (S3 3.8).

    One group per manager; with two groups, the second belongs either to
    the same World or to a second World W2. Members may be measured. With `requests`
    the worlds send their `add` and `remove` as requests with a `request_id` and hold
    the replies (the families of the property tests do not).
    """
    rng = random.Random(seed)
    horizon = rng.randint(12, 30)
    instance_lookahead = rng.choice([0, 1])
    measured = rng.random() < 0.25
    second = rng.choice([None, "W", "W2"])

    def group(name: str, requester: str) -> DynamicGroup:
        return DynamicGroup(
            id=name,
            instance=ComponentDecl(
                INSTANCE,
                lookahead=instance_lookahead,
                duration=DurationSource.MEASURED
                if measured
                else DurationSource.DECLARED,
            ),
            connections=(
                Connection(requester, "obs", INSTANCE, "obs"),
                Connection(INSTANCE, "act", requester, "act"),
                Connection(INSTANCE, "act", "Log", "in"),
            ),
            max_instances=rng.randint(1, 3),
            managers=(requester,),
        )

    groups = [group("agents", "W")]
    if second is not None:
        groups.append(group("crowd", second))
    pop_ports = {
        "pop": PortKind.DYNAMIC_INSTANCE_REQUEST,
        "pop-reply": PortKind.DYNAMIC_INSTANCE_REPLY,
    }
    worlds = ["W"] + (["W2"] if second == "W2" else [])
    checkpoints, injections = _extras(rng, ["Log", *worlds], horizon, "in")
    spec = ScheduleSpec(
        instances=(
            *(ComponentDecl(w, ports=pop_ports) for w in worlds),
            ComponentDecl("Log", run_ending=rng.random() < 0.3),
        ),
        connections=(),
        dynamic_instances=tuple(groups),
        same_instant_order=SeededShuffle(rng.randrange(2**32)),
        end_time=horizon,
        max_microsteps_per_instant=10,
        checkpoints=checkpoints,
        injections=injections,
    )
    owned = {w: tuple(t.id for t in groups if t.managers == (w,)) for w in worlds}
    log_end = rng.random() < 0.5

    def make() -> dict[str, Component]:
        def log(
            state: object,
            t: int,
            timers: tuple[TimerView, ...],
            inputs: tuple[InputView, ...],
        ) -> tuple[object, Reaction]:
            n = (state if isinstance(state, int) else 0) + len(inputs)
            end = End("enough", "") if log_end and n >= 4 else None
            return n, Reaction(end=end)

        components: dict[str, Component] = {
            w: Sdk(
                World(horizon, seed + k, owned[w], request_ids=requests),
                initial=[TimerSet("tick", k)],
            )
            for k, w in enumerate(worlds)
        }
        components["Log"] = Sdk(log)
        return components

    def instance_of(added: InstanceAdded) -> Component:
        return Sdk(
            RandomBehaviour(
                added.instance,
                instance_lookahead,
                ("act",),
                horizon,
                0.05,
                atomic=measured,
            ),
            initial=[TimerSet("born", added.add_time)] if seed % 2 else [],
        )

    return Scenario(spec, make, {t.id: instance_of for t in groups}, {}, _duration)


@dataclass
class Networked:
    """A behaviour whose calls also make network requests, deterministic in what it
    has seen: `declared` requests of 0 to 7 ticks and `measured` ones, live or
    served again from a source execution (S4 4.5.6). A measured component takes
    `measured` routes only."""

    inner: Callable[..., tuple[object, Reaction]]
    name: str
    measured: bool

    def __call__(
        self,
        state: object,
        t: int,
        timers: tuple[TimerView, ...],
        inputs: tuple[InputView, ...],
    ) -> tuple[object, Reaction]:
        key = _digest(
            "net",
            self.name,
            state,
            t,
            [i.value for i in inputs],
            [x.id for x in timers],
        )
        rng = random.Random(key)
        state, reaction = self.inner(state, t, timers, inputs)
        exchanges: list[Exchange] = []
        for _ in range(rng.choice([0, 0, 1, 2, 3])):
            kind = rng.random()
            if kind < 0.5 and not self.measured:
                exchanges.append(
                    Exchange(duration=Fraction(rng.choice([0, 1, 1, 3, 7]), 10))
                )
            else:
                start_ns = rng.randrange(4) * 10**8
                end_ns = start_ns + rng.randrange(5) * 10**8 + rng.choice([0, 1])
                source = rng.choice([None, None, "e1", "e2"])
                exchanges.append(Exchange(wall=(start_ns, end_ns), source=source))
        return state, replace(reaction, network=tuple(exchanges))


def networked(family: Callable[[int], Scenario]) -> Callable[[int], Scenario]:
    """`family` with routes on a random subset of instances and groups."""

    def scenario(seed: int) -> Scenario:
        base = family(seed)
        rng = random.Random(_digest("routes", seed))
        routed = {d.name for d in base.spec.instances if rng.random() < 0.6}
        routed_groups = {
            g.id for g in base.spec.dynamic_instances if rng.random() < 0.6
        }
        spec = replace(
            base.spec,
            instances=tuple(
                replace(d, routes=d.name in routed) for d in base.spec.instances
            ),
            dynamic_instances=tuple(
                replace(g, instance=replace(g.instance, routes=g.id in routed_groups))
                for g in base.spec.dynamic_instances
            ),
        )
        decls = {d.name: d for d in spec.instances}
        groups = {g.id: g for g in spec.dynamic_instances}

        def wrap(component: Component, name: str, decl: ComponentDecl) -> Component:
            if decl.routes and isinstance(component, Sdk):
                component.behaviour = Networked(
                    component.behaviour,
                    name,
                    decl.duration is DurationSource.MEASURED,
                )
            return component

        def make() -> dict[str, Component]:
            return {
                name: wrap(component, name, decls[name])
                for name, component in base.make().items()
            }

        def member(group: str) -> Callable[[InstanceAdded], Component]:
            factory = base.groups[group]
            return lambda added: wrap(
                factory(added), added.instance, groups[group].instance
            )

        return Scenario(
            spec,
            make,
            {group: member(group) for group in base.groups},
            base.durations,
            base.measured_duration,
        )

    return scenario


FAMILIES = {
    "graph": graph_scenario,
    "requests": request_scenario,
    "population": population_scenario,
}
"""The families without network time, which other test modules drive through hosts."""
NETWORKED = {
    **FAMILIES,
    "graph+net": networked(graph_scenario),
    "requests+net": networked(request_scenario),
    "population+net": networked(population_scenario),
}
"""Every family, with network time: for drivers that pass each call's charge."""


def _executor(scenario: Scenario, sloppy: int | None = None) -> Executor:
    components = scenario.make()
    groups = scenario.groups
    if sloppy is not None:
        components = {
            name: Sloppy(c, _digest(sloppy, name)) for name, c in components.items()
        }
        groups = {
            key: (
                lambda added, f=factory: Sloppy(
                    f(added), _digest(sloppy, added.instance)
                )
            )
            for key, factory in groups.items()
        }
    executor = start(
        scenario.spec,
        components,
        groups,
        {name: list(d) for name, d in scenario.durations.items()},
        scenario.measured_duration,
    )
    return executor


def _summary_with_digest(executor: Executor) -> dict[str, object]:
    result = summary(executor)
    result["trajectory_digest"] = (
        executor.scheduler.trajectory().digest()
        if not executor.journals
        else Trajectory.of(executor.journal(), executor.scheduler.end).digest()
    )
    return result


def _run(
    scenario: Scenario,
    seed: int | None,
    bounds: str = "max",
    eager: EagerPolicy | None = None,
    restore: float = 0.0,
) -> dict[str, object]:
    executor = _executor(scenario)
    drive(executor, seed=seed, bounds=bounds, eager=eager, restore=restore)
    assert not executor.violations, executor.violations
    return _summary_with_digest(executor)


@pytest.mark.parametrize("family", sorted(NETWORKED))
def test_dispatch_order_invariance(family: str) -> None:
    """Every order of calls and completions, with 1-4 workers, gives one trajectory."""
    ends: set[str] = set()
    for seed in range(SCENARIOS):
        scenario = NETWORKED[family](seed)
        reference = _run(scenario, None)
        for order in range(ORDERS):
            assert _run(scenario, 1000 * seed + order) == reference, (
                family,
                seed,
                order,
            )
        end = reference["end"]
        assert isinstance(end, list)
        ends.add(end[0][0])
    # The scenarios reach several end conditions.
    assert len(ends) >= 2, ends


@pytest.mark.parametrize("family", ["graph", "population"])
def test_shared_recording_dispatch_order(
    family: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def order(scenario: Scenario, seed: int | None):
        executor = _executor(scenario)
        selected = []
        complete = executor.complete

        def record(name: str) -> None:
            request, _ = executor.flights[name]
            if executor.scheduler.declaration(name).recording_routes:
                selected.append((request.batch_position, name))
            complete(name)

        with monkeypatch.context() as patch:
            patch.setattr(executor, "complete", record)
            drive(executor, seed=seed, workers=4)
        assert not executor.violations
        return selected

    def grant(decl: ComponentDecl) -> ComponentDecl:
        return replace(decl, routes=True, recording_routes=frozenset({"shared.test"}))

    negative = False
    for seed in range(32):
        scenario = FAMILIES[family](seed)
        schedule = scenario.spec
        scenario.spec = replace(
            schedule,
            max_messages=None,
            max_microsteps_per_instant=None,
            instances=tuple(
                grant(decl) if index != 2 else decl
                for index, original in enumerate(schedule.instances)
                for decl in (replace(original, max_messages=None, run_ending=False),)
            ),
            dynamic_instances=tuple(
                replace(group, instance=grant(group.instance))
                for group in schedule.dynamic_instances
            ),
        )
        expected = order(scenario, None)
        assert expected == sorted(expected)
        for completion in range(5):
            shuffled = 100 * seed + completion
            assert order(scenario, shuffled) == expected, (seed, shuffled)
        if not negative:
            with monkeypatch.context() as patch:
                patch.setattr(
                    engine_module.Scheduler, "_recording_turn", lambda *args: True
                )
                negative = any(order(scenario, i) != expected for i in range(5))
    assert negative, "random completion order must distinguish unrestricted dispatch"


def test_dispatch_order_invariance_removed_and_ended() -> None:
    """A member removed and ended gets one drop reason, in every order of commits."""
    seed = 213
    scenario = FAMILIES["population"](seed)
    reference = _run(scenario, None)
    for order in range(ORDERS):
        assert _run(scenario, 1000 * seed + order) == reference, (seed, order)


@pytest.mark.parametrize("family", sorted(NETWORKED))
def test_bound_invariance(family: str) -> None:
    """The smallest legal bounds and random legal bounds change nothing (4.14)."""
    for seed in range(SCENARIOS):
        scenario = NETWORKED[family](seed)
        reference = _run(scenario, None)
        assert _run(scenario, 7 + seed, bounds="min") == reference, (family, seed)
        assert _run(scenario, 11 + seed, bounds="random") == reference, (family, seed)


def test_soundness_check_fires_when_safe_time_is_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A negative control: with safe time ignoring every path term, the engine's
    soundness assertion (or the invariance check) catches the error."""

    def careless(view: GraphView, name: str) -> SafeTime:
        return SafeTime(view.framework, None, view.framework, None, None, None)

    monkeypatch.setattr(engine_module, "safe_time", careless)
    caught = 0
    for seed in range(40):
        scenario = graph_scenario(seed)
        try:
            reference = _run(scenario, None)
            if any(_run(scenario, 5000 + k) != reference for k in range(3)):
                caught += 1
        except (SchedulerInvariantError, EarlyInput):
            caught += 1
        except AssertionError:
            caught += 1
    assert caught >= 10, caught


@pytest.mark.parametrize("family", sorted(NETWORKED))
def test_restoring_the_framework_state_at_random_cuts(family: str) -> None:
    """M-10: continuing from `state()` at random cuts gives the same trajectory.

    The driver restores a new engine from the portable state (checked to be
    canonical and to round-trip) at random points without calls in flight.
    """
    restored = 0
    for seed in range(SCENARIOS):
        scenario = NETWORKED[family](seed)
        reference = _run(scenario, None)
        executor = _executor(scenario)
        drive(executor, seed=3000 + seed, restore=0.15)
        assert not executor.violations
        assert _summary_with_digest(executor) == reference, (family, seed)
        restored += executor.restores
    assert restored > SCENARIOS


@pytest.mark.parametrize("family", sorted(NETWORKED))
def test_eager_threshold_policy_changes_nothing(family: str) -> None:
    """`threshold(Δ)` eager calls (random bounds; results that re-set timers)
    give the trajectory of `never` (S4 4.13, 4.14)."""
    eager_calls = 0
    for seed in range(SCENARIOS):
        scenario = NETWORKED[family](seed)
        reference = _run(scenario, None)
        for k, delta in enumerate((0, 2, 5)):
            executor = _executor(scenario)
            drive(executor, seed=7000 + 10 * seed + k, eager=Threshold(delta))
            assert not executor.violations, executor.violations
            assert _summary_with_digest(executor) == reference, (family, seed, delta)
            eager_calls += sum(_eager_seen(c) for c in executor.components.values())
    assert eager_calls > 0


def _eager_seen(component: Component) -> bool:
    calls = getattr(component, "calls", [])
    return any(call.batch_position is None for call in calls)


@pytest.mark.parametrize("family", sorted(NETWORKED))
def test_sloppy_results_are_refused_without_effect(family: str) -> None:
    """Backdated results, outputs at the bound time, reused request ids and
    duplicate timer ids are refused; the engine state and the journal are
    unchanged after each refusal, and the corrected result then commits."""
    sabotaged = 0
    for seed in range(SCENARIOS // 2):
        scenario = NETWORKED[family](seed)
        reference = _run(scenario, None)
        executor = _executor(scenario, sloppy=seed)
        executor.stop_on_violation = False
        drive(executor, seed=9000 + seed)
        record = summary(executor)
        reference.pop("trajectory_digest")
        violations = record.pop("violations")
        reference.pop("violations")
        assert record == reference, (family, seed)
        assert isinstance(violations, dict)
        assert len(executor.violations) == executor.refusals_checked
        # Retired instances leave framework state. Their refusals remain in
        # journal history; the end record summarizes retained components only.
        retained = set(executor.scheduler.components)
        assert violations == dict(
            Counter(v.component for v in executor.violations if v.component in retained)
        )
        assert {v.kind for v in executor.violations} <= {
            ViolationKind.T_END_BEFORE_BATCH,
            ViolationKind.OUTPUT_AT_BOUND_TIME,
            ViolationKind.OUTPUT_BELOW_LOWER_BOUND,
            ViolationKind.REQUEST_ID_REUSED,
            ViolationKind.DUPLICATE_TIMER_ID,
        }
        sabotaged += executor.refusals_checked
    assert sabotaged > SCENARIOS


def test_draining_cut_with_waits_and_open_requests() -> None:
    from awere.schedule.engine import Scheduler
    from awere.schedule.model import Result

    spec = ScheduleSpec(
        instances=(
            ComponentDecl("A"),
            ComponentDecl("B", ports={"ask": PortKind.REQUEST}),
            ComponentDecl("R", run_ending=True),
            ComponentDecl("S", ports={"reply": PortKind.REPLY}),
        ),
        connections=(
            Connection("A", "out", "B", "in"),
            Connection("B", "ask", "S", "q"),
            Connection("S", "reply", "B", "response"),
        ),
    )
    for ending in (False, True):
        digests = set()
        cuts = set()
        for seed in range(100):
            rng = random.Random(seed)
            s = Scheduler(
                spec,
                {
                    "A": [TimerSet("go", 0)],
                    "B": [TimerSet("go", 0), TimerSet("again", 5)],
                    "R": [TimerSet("stop", 1)],
                },
            )
            while s.end is None:
                ready = list(s.callable())
                flights = list(s.in_flight())
                if ready and (not flights or rng.random() < 0.65):
                    s.build_call(rng.choice(ready))
                elif flights:
                    name = rng.choice(flights)
                    if name == "R":
                        result = Result(1, end=End("done", ""))
                    elif name == "A":
                        result = Result(0, (Output("out", 1),))
                    elif name == "S":
                        result = Result(5)
                    elif s.tau(name) == Position(0, 0):
                        result = Result(0, wake_on=WakeOnTimers())
                    else:
                        result = Result(
                            5,
                            (Output("ask", 1, request_id="x"),),
                            end=End("done", "") if ending else None,
                        )
                    s.accept(name, result)
                else:
                    assert s.step_framework() is not None
            cuts.add((bool(s.end.held), bool(s.end.unanswered)))
            digests.add(s.trajectory().digest())
        assert len(cuts) > 1
        assert len(digests) == 1
