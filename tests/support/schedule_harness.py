"""In-process scripted components and a simulated executor for `awere.schedule`.

Components are deterministic functions from (state, batch, bound) to a result.
`Sdk` plays the role of the reference SDK (docs/reference/api/components.md): it ends a call at once on an
output or `end` (R3), performs the component's own delayed steps only before the
bound time and otherwise returns them as completion timers, and re-asserts
`wake_on` while waiting. A behaviour sees only times, never microsteps or bounds.

`drive` runs a scenario with a seeded random executor that dispatches callable
components and completes calls in random orders, with a random number of workers
and, optionally, random legal bounds. Every run of one scenario must give the
same trajectory (S4 4.7.2 item 6, 4.14).

`spec_from_json` and `TableBehaviour` read the language-neutral scenario format
of the scheduling vectors (spec/vectors/scheduling-1-*.json).
"""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Protocol, cast

from awere.base.canonical import canonical_bytes
from awere.logical_time.position import Position, after
from awere.schedule.changes import check_injection
from awere.schedule.engine import Bound, InstanceAdded, Scheduler
from awere.schedule.model import (
    INSTANCE,
    CallRequest,
    ComponentDecl,
    Connection,
    DurationSource,
    DynamicGroup,
    End,
    Injection,
    InputView,
    Output,
    PortKind,
    Priority,
    Result,
    ReturnViolation,
    SameInstantOrder,
    ScheduleSpec,
    SeededShuffle,
    TimerSet,
    TimerView,
    WakeOn,
    WakeOnReplies,
    WakeOnTimers,
    get_objects,
)
from awere.schedule.network import NANOSECONDS, Exchange
from awere.schedule.order import sender_order
from awere.schedule.policy import EagerPolicy
from awere.schedule.records import Journal, Trajectory
from awere.schedule.safetime import (
    GraphView,
    NodeView,
    VirtualInstance,
    before,
    call_bound,
    earliest,
    safe_time,
    start_position,
)
from tests.support.network_double import NetworkDouble

STEP_TIMER = "~step"
"""The prefix of the SDK's own completion timers."""


def is_step_timer(name: str) -> bool:
    return name.startswith(STEP_TIMER)


class Component(Protocol):
    """An in-process component: `initialize` and `advance`."""

    def initialize(self, t0: int) -> list[TimerSet]: ...

    def advance(self, request: CallRequest) -> Result: ...


# Behaviours and the SDK -----------------------------------------------------------


@dataclass(frozen=True)
class Step:
    """Delayed activity at absolute time `at`: outputs, timers and maybe `end`."""

    at: int
    outputs: tuple[Output, ...] = ()
    timers: tuple[TimerSet, ...] = ()
    end: End | None = None
    then: Step | None = None


@dataclass(frozen=True)
class Reaction:
    """A behaviour's reaction to a batch at time t.

    `outputs` and `end` happen at t. `step` is activity at a later time (or at t,
    as a zero-delay continuation). `wake_on` starts waiting; `wake_on_any`
    drops a wait. `network` are the requests the handlers make in the call, as the
    mediator settles them (`NetworkDouble`).
    """

    outputs: tuple[Output, ...] = ()
    timers: tuple[TimerSet, ...] = ()
    cancel: tuple[str, ...] = ()
    end: End | None = None
    step: Step | None = None
    wake_on: WakeOn | None = None
    wake_on_any: bool = False
    network: tuple[Exchange, ...] = ()


type Behaviour = Callable[
    [object, int, tuple[TimerView, ...], tuple[InputView, ...]],
    tuple[object, Reaction],
]


class Sdk:
    """A component built from a behaviour, following S2 2.5 and S4 4.5.3."""

    def __init__(
        self,
        behaviour: Behaviour,
        *,
        state: object = None,
        initial: Sequence[TimerSet] = (),
        relative_initial: bool = False,
    ) -> None:
        self.behaviour = behaviour
        self.state = state
        self.initial = tuple(initial)
        self.relative_initial = relative_initial
        self.pending: dict[str, Step] = {}
        self.steps = 0
        self.live: dict[str, int] = {}
        """The timers this component has set and not seen fire or cancelled."""
        self.waiting: WakeOn | None = None
        self.calls: list[CallRequest] = []
        self.network: NetworkDouble | None = None
        """Where the call's requests are settled; set by `start`."""

    def initialize(self, t0: int) -> list[TimerSet]:
        timers = list(self.initial)
        if self.relative_initial:
            timers = [TimerSet(t.id, t.at + t0) for t in self.initial]
        self.live.update((t.id, t.at) for t in timers)
        return timers

    def _eager(self, request: CallRequest) -> Result:
        """An eager call (S4 4.13): no outputs; re-set some timers unchanged.

        Timers after the bound time sit at (T, 0) whoever set them, so setting
        them again with the same id and time changes nothing in the model.
        """
        assert request.bound is not None
        self.calls.append(request)
        rng = random.Random(request.execution)
        again = tuple(
            TimerSet(name, at)
            for name, at in sorted(self.live.items())
            if at > request.bound and rng.random() < 0.5
        )
        return Result(t_end=rng.randint(request.t, request.bound), timers=again)

    def _defer(self, step: Step, timers: list[TimerSet]) -> None:
        """Keep `step` as a completion timer."""
        name = f"{STEP_TIMER}-{self.steps:08d}"
        self.steps += 1
        self.pending[name] = step
        timers.append(TimerSet(name, step.at))

    def advance(self, request: CallRequest) -> Result:
        if request.batch_position is None:
            return self._eager(request)
        for timer in request.timers:
            self.live.pop(timer.id, None)
        result = self._advance(request)
        for name in result.cancel:
            self.live.pop(name, None)
        for timer in result.timers:
            self.live[timer.id] = timer.at
        if request.measured:
            # The framework measures the call; a measured result has no t_end.
            return Result(
                t_end=None,
                outputs=result.outputs,
                timers=result.timers,
                cancel=result.cancel,
                wake_on=result.wake_on,
                end=result.end,
            )
        return result

    def _advance(self, request: CallRequest) -> Result:
        self.calls.append(request)
        # The batch time. A measured component's deferred timers keep their own
        # time, which can lie before τ (S4 4.8 item 5).
        if request.inputs:
            t_b = request.inputs[0].effective
        elif request.timers:
            t_b = max(request.t, request.timers[0].at)
        else:
            t_b = request.t
        bound = request.bound
        own = tuple(t for t in request.timers if not is_step_timer(t.id))
        outputs: list[Output] = []
        timers: list[TimerSet] = []
        cancel: list[str] = []
        end: End | None = None
        steps: list[Step] = []
        for timer in request.timers:
            if is_step_timer(timer.id):
                fired = self.pending.pop(timer.id)
                assert fired.at <= t_b
                outputs.extend(fired.outputs)
                timers.extend(fired.timers)
                end = end or fired.end
                if fired.then is not None:
                    # After a busy call the step fires late (S4 4.5.6 item 6); what
                    # it started cannot lie before the batch time.
                    steps.append(_not_before(fired.then, t_b))
        if self.waiting is not None:
            if isinstance(self.waiting, WakeOnTimers):
                if own:
                    self.waiting = None
            elif any(i.reply_to in self.waiting.ids for i in request.inputs):
                self.waiting = None
        if own or request.inputs:
            self.state, reaction = self.behaviour(self.state, t_b, own, request.inputs)
            outputs.extend(reaction.outputs)
            timers.extend(reaction.timers)
            cancel.extend(reaction.cancel)
            end = end or reaction.end
            if reaction.step is not None:
                steps.append(reaction.step)
            if reaction.wake_on_any:
                self.waiting = None
            if reaction.wake_on is not None:
                self.waiting = reaction.wake_on
            if reaction.network:
                assert self.network is not None, "a request without a network"
                self.network.record(request.execution, reaction.network)
        # A timer set in the past is moved to the batch time, as the SDK does.
        timers = [TimerSet(x.id, max(x.at, t_b)) for x in timers]
        if outputs or end is not None:
            # R3: return at once, at the time of the outputs or the end.
            if end is None:
                for step in steps:
                    self._defer(step, timers)
            return self._result(t_b, outputs, timers, cancel, end)
        # Without outputs, the earliest new step may happen inside this call when it
        # lies before the bound time and before every timer this result sets.
        steps.sort(key=lambda step: step.at)
        while steps:
            step = steps.pop(0)
            earliest_timer = min(
                [t.at for t in timers] + [s.at for s in steps], default=None
            )
            inside = step.at == t_b or (
                (bound is None or step.at < bound)
                and (earliest_timer is None or step.at < earliest_timer)
            )
            if not inside:
                self._defer(step, timers)
                for later in steps:
                    self._defer(later, timers)
                break
            timers.extend(step.timers)
            if step.outputs or step.end is not None:
                if step.end is None:
                    if step.then is not None:
                        steps.append(step.then)
                    for later in steps:
                        self._defer(later, timers)
                return self._result(
                    step.at, list(step.outputs), timers, cancel, step.end
                )
            if step.then is not None:
                steps.append(step.then)
                steps.sort(key=lambda step: step.at)
        t_end = t_b if bound is None else bound
        if timers:
            t_end = min(t_end, *(t.at for t in timers))
        return self._result(max(t_end, t_b), outputs, timers, cancel, None)

    def _result(
        self,
        t_end: int,
        outputs: list[Output],
        timers: list[TimerSet],
        cancel: list[str],
        end: End | None,
    ) -> Result:
        return Result(
            t_end=t_end,
            outputs=tuple(outputs),
            timers=tuple(timers),
            cancel=tuple(cancel),
            wake_on=self.waiting if end is None else None,
            end=end,
        )


def _not_before(step: Step, t: int) -> Step:
    if step.at >= t:
        return step
    return Step(t, step.outputs, step.timers, step.end, step.then)


class Raw:
    """A component that returns the given results in order, whatever it is handed."""

    def __init__(
        self, results: Sequence[Result], initial: Sequence[TimerSet] = ()
    ) -> None:
        self.results = list(results)
        self.initial = list(initial)
        self.calls: list[CallRequest] = []

    def initialize(self, t0: int) -> list[TimerSet]:
        return list(self.initial)

    def advance(self, request: CallRequest) -> Result:
        self.calls.append(request)
        return self.results.pop(0)


# The JSON scenario format ---------------------------------------------------------


def position(value: object) -> Position:
    assert isinstance(value, list) and len(value) == 2
    t, m = value
    assert isinstance(t, int) and isinstance(m, int)
    return Position(t, m)


def optional_position(value: object) -> Position | None:
    return None if value is None else position(value)


def pair(value: Position | None) -> list[int] | None:
    return None if value is None else [value.t_ticks, value.microstep]


def _decl(name: str, data: Mapping[str, object]) -> ComponentDecl:
    ports = cast(Mapping[str, str], data.get("ports", {}))
    order = data.get("same_instant_order")
    return ComponentDecl(
        name=name,
        lookahead=cast(int, data.get("lookahead", 0)),
        duration=DurationSource(cast(str, data.get("duration", "declared"))),
        sampled=cast(int | None, data.get("sampled")),
        run_ending=cast(bool, data.get("run_ending", False)),
        routes=cast(bool, data.get("routes", False)),
        concurrency_limit=cast(int | None, data.get("concurrency_limit")),
        ports={port: PortKind(kind) for port, kind in ports.items()},
        max_messages=cast(int | None, data.get("max_messages")),
        same_instant_order=None if order is None else _order(order),
    )


def _order(data: object) -> SameInstantOrder:
    assert isinstance(data, dict)
    if "priority" in data:
        return Priority(tuple(data["priority"]), cast(int, data.get("seed", 0)))
    return SeededShuffle(cast(int, data["seeded_shuffle"]))


def _connection(data: object) -> Connection:
    assert isinstance(data, list) and len(data) == 4
    sender, out_port, receiver, in_port = data
    return Connection(sender, out_port, receiver, in_port)


def spec_from_json(lock: Mapping[str, object]) -> ScheduleSpec:
    """A `ScheduleSpec` from the `lock` member of a scheduling vector."""
    components = cast(Mapping[str, Mapping[str, object]], lock["instances"])
    groups = []
    for item in cast(list[Mapping[str, object]], lock.get("dynamic_instances", [])):
        groups.append(
            DynamicGroup(
                id=cast(str, item["id"]),
                instance=_decl(INSTANCE, cast(Mapping[str, object], item["instance"])),
                connections=tuple(
                    _connection(c) for c in cast(list[object], item["connections"])
                ),
                max_instances=cast(int, item["max_instances"]),
                managers=tuple(cast(list[str], item["managers"])),
            )
        )
    injections = tuple(
        Injection(
            position=position(item["position"]),
            instance=cast(str, item["instance"]),
            port=cast(str, item["port"]),
            value=item.get("value"),
        )
        for item in cast(list[Mapping[str, object]], lock.get("injections", []))
    )
    order = lock.get("same_instant_order")
    return ScheduleSpec(
        instances=tuple(_decl(name, data) for name, data in components.items()),
        connections=tuple(
            _connection(c) for c in cast(list[object], lock.get("connections", []))
        ),
        dynamic_instances=tuple(groups),
        same_instant_order=SeededShuffle(0) if order is None else _order(order),
        end_time=cast(int | None, lock.get("end_time")),
        checkpoints=tuple(cast(list[int], lock.get("checkpoints", []))),
        injections=injections,
        max_messages=cast(int | None, lock.get("max_messages")),
        max_microsteps_per_instant=cast(
            int | None, lock.get("max_microsteps_per_instant")
        ),
    )


def _output(data: Mapping[str, object], matched: InputView | None) -> Output:
    reply_to = data.get("reply_to")
    if reply_to == "$input":
        assert matched is not None
        reply_to = matched.id
    return Output(
        port=cast(str, data["port"]),
        value=data.get("value"),
        request_id=cast(str | None, data.get("request_id")),
        reply_to=cast(str | None, reply_to),
        object_pointers=get_objects(data),
        receiver=cast(str | None, data.get("receiver")),
    )


def _timer(data: Mapping[str, object], t: int) -> TimerSet:
    at = data["at"]
    if isinstance(at, str):
        assert at.startswith("+")
        at = t + int(at[1:])
    assert isinstance(at, int)
    return TimerSet(cast(str, data["id"]), at)


def _wake(data: object) -> WakeOn:
    if data == "timers":
        return WakeOnTimers()
    assert isinstance(data, dict)
    return WakeOnReplies(frozenset(cast(list[str], data["replies"])))


@dataclass
class TableBehaviour:
    """A behaviour given as a table of rules (the vector format).

    Each item of a batch (timers in id order, then inputs in batch order) is
    matched against the rules in order; the first rule that matches and has
    firings left applies. A rule is ``{"on": {...}, "do": {...}, "times": n}``:

    - ``on``: ``{"timer": id}``, ``{"input": value}``, ``{"port": name}``,
      ``{"from": sender}``, ``{"reply": true}`` or ``{"any": true}``; ``before``
      and ``from_time`` restrict the batch time.
    - ``do``: ``emit`` (outputs at the batch time; ``reply_to: "$input"`` replies
      to the matched input), ``set`` (timers, ``at`` absolute or ``"+d"``),
      ``cancel``, ``step`` (``{after, emit, set, end, then}``: activity at t +
      after), ``end`` (``{outcome, reason}``), ``wake_on`` (``"timers"`` or
      ``{"replies": [...]}``), ``wake_on_any`` and ``network``: the call's
      requests, each ``{"declared": D}`` (a `declared` route of duration D ticks) or
      ``{"measured": [start, end], "source"?: execution}`` (a wall interval in ticks
      of a `measured` route; with ``source``, a reply served again from that
      source execution, else live).

    The effects of every matched item are merged; at most one ``step`` is allowed
    per batch.
    """

    rules: list[dict[str, object]]
    fired: dict[int, int] = field(default_factory=dict)
    timebase: int = 10

    def __call__(
        self,
        state: object,
        t: int,
        timers: tuple[TimerView, ...],
        inputs: tuple[InputView, ...],
    ) -> tuple[object, Reaction]:
        reaction = Reaction()
        items: list[TimerView | InputView] = [*timers, *inputs]
        for item in items:
            index = self._match(item, t)
            if index is None:
                continue
            self.fired[index] = self.fired.get(index, 0) + 1
            action = cast(Mapping[str, object], self.rules[index].get("do", {}))
            matched = item if isinstance(item, InputView) else None
            reaction = _merge(reaction, self._reaction(action, t, matched))
        return state, reaction

    def _match(self, item: TimerView | InputView, t: int) -> int | None:
        for index, rule in enumerate(self.rules):
            times = rule.get("times")
            if times is not None and self.fired.get(index, 0) >= cast(int, times):
                continue
            on = cast(Mapping[str, object], rule.get("on", {}))
            if "before" in on and not t < cast(int, on["before"]):
                continue
            if "from_time" in on and not t >= cast(int, on["from_time"]):
                continue
            if on.get("any"):
                return index
            if isinstance(item, TimerView):
                if on.get("timer") == item.id:
                    return index
                continue
            if "timer" in on:
                continue
            if "input" in on and on["input"] != item.value:
                continue
            if "port" in on and on["port"] != item.port:
                continue
            if "from" in on and on["from"] != item.sender:
                continue
            if on.get("reply") and item.reply_to is None:
                continue
            return index
        return None

    def _reaction(
        self, action: Mapping[str, object], t: int, matched: InputView | None
    ) -> Reaction:
        end = action.get("end")
        wake = action.get("wake_on")
        return Reaction(
            outputs=tuple(
                _output(o, matched)
                for o in cast(list[Mapping[str, object]], action.get("emit", []))
            ),
            timers=tuple(
                _timer(s, t)
                for s in cast(list[Mapping[str, object]], action.get("set", []))
            ),
            cancel=tuple(cast(list[str], action.get("cancel", []))),
            end=None if end is None else _end(end),
            step=_step(action.get("step"), t, matched),
            wake_on=None if wake is None else _wake(wake),
            wake_on_any=bool(action.get("wake_on_any", False)),
            network=tuple(
                exchange(e, self.timebase)
                for e in cast(list[Mapping[str, object]], action.get("network", []))
            ),
        )


def exchange(data: Mapping[str, object], timebase: int) -> Exchange:
    """An exchange of the vector format, in ticks of `timebase`."""
    if "declared" in data:
        return Exchange(duration=Fraction(cast(int, data["declared"]), timebase))
    start, end = cast(list[int], data["measured"])
    scale = NANOSECONDS // timebase
    assert scale * timebase == NANOSECONDS
    return Exchange(
        wall=(start * scale, end * scale), source=cast(str | None, data.get("source"))
    )


def _end(data: object) -> End:
    assert isinstance(data, dict)
    return End(cast(str, data["outcome"]), cast(str, data.get("reason", "")))


def _step(data: object, t: int, matched: InputView | None) -> Step | None:
    if data is None:
        return None
    assert isinstance(data, dict)
    at = t + cast(int, data.get("after", 0))
    end = data.get("end")
    return Step(
        at=at,
        outputs=tuple(_output(o, matched) for o in data.get("emit", [])),
        timers=tuple(_timer(s, at) for s in data.get("set", [])),
        end=None if end is None else _end(end),
        then=_step(data.get("then"), at, matched),
    )


def _merge(a: Reaction, b: Reaction) -> Reaction:
    assert a.step is None or b.step is None, "one step per batch"
    return Reaction(
        outputs=a.outputs + b.outputs,
        timers=a.timers + b.timers,
        cancel=a.cancel + b.cancel,
        end=a.end or b.end,
        step=a.step or b.step,
        wake_on=b.wake_on or a.wake_on,
        wake_on_any=a.wake_on_any or b.wake_on_any,
        network=a.network + b.network,
    )


def table_component(data: Mapping[str, object], timebase: int = 10) -> Component:
    """A component from a vector's behaviour entry."""
    initial = [
        _timer(t, 0) for t in cast(list[Mapping[str, object]], data.get("initial", []))
    ]
    if "raw" in data:
        return Raw([_raw_result(r) for r in cast(list[object], data["raw"])], initial)
    rules = cast(list[dict[str, object]], data.get("rules", []))
    return Sdk(
        TableBehaviour(rules, timebase=timebase), initial=initial, relative_initial=True
    )


def _raw_result(data: object) -> Result:
    assert isinstance(data, dict)
    end = data.get("end")
    return Result(
        t_end=cast(int | None, data.get("t_end")),
        outputs=tuple(
            Output(
                port=o["port"],
                value=o.get("value"),
                request_id=o.get("request_id"),
                reply_to=o.get("reply_to"),
                stamp=o.get("stamp"),
                object_pointers=get_objects(o),
                receiver=o.get("receiver"),
            )
            for o in data.get("outputs", [])
        ),
        timers=tuple(TimerSet(t["id"], t["at"]) for t in data.get("set", [])),
        cancel=tuple(data.get("cancel", [])),
        end=None if end is None else _end(end),
    )


# The simulated executor -----------------------------------------------------------


type BoundMode = str
"""``"max"`` (B), ``"min"`` ((t_b, m_b + 1)) or ``"random"`` (any legal B')."""


@dataclass
class Executor:
    """A run in progress: the engine, its components and the calls in flight.

    `journals` holds the journals of earlier engines when the run was restored
    from a framework state (`restore`). Measured durations come from `durations`
    (a recorded table per component) or else from `measured_duration`.
    """

    spec: ScheduleSpec
    scheduler: Scheduler
    components: dict[str, Component]
    dynamic_instances: Mapping[str, Callable[[InstanceAdded], Component]]
    flights: dict[str, tuple[CallRequest, Result]] = field(default_factory=dict)
    to_initialize: list[InstanceAdded] = field(default_factory=list)
    violations: list[ReturnViolation] = field(default_factory=list)
    stop_on_violation: bool = True
    durations: dict[str, list[int]] = field(default_factory=dict)
    measured_duration: Callable[[str, CallRequest], int] | None = None
    call_duration: dict[str, int] = field(default_factory=dict)
    elapsed: dict[str, int] = field(default_factory=dict)
    """Simulated wall time w of measured calls in flight, in ticks."""
    journals: list[Journal] = field(default_factory=list)
    restores: int = 0
    refusals_checked: int = 0
    network: NetworkDouble = field(default_factory=lambda: NetworkDouble(10))
    """Network time: the charge of each call, from the requests its component
    reported (`NetworkDouble`)."""

    def attach(self, component: Component) -> Component:
        """Connect a component (or the one a wrapper holds) to the network double."""
        inner = component.inner if isinstance(component, Sloppy) else component
        if isinstance(inner, Sdk):
            inner.network = self.network
        return component

    def settle(self) -> None:
        """Process framework events until none is due."""
        while self.scheduler.step_framework(self.elapsed) is not None:
            pass

    def call(self, name: str, bound: Position | None | Bound = Bound.DEFAULT) -> None:
        request = self.scheduler.build_call(name, bound=bound, elapsed=self.elapsed)
        self._run(name, request)

    def eager(self, name: str, bound: Position) -> None:
        request = self.scheduler.build_eager_call(name, bound, elapsed=self.elapsed)
        self._run(name, request)

    def _run(self, name: str, request: CallRequest) -> None:
        if request.measured:
            if name in self.durations:
                duration = self.durations[name].pop(0)
            else:
                assert self.measured_duration is not None
                duration = self.measured_duration(name, request)
            self.call_duration[name] = duration
            self.elapsed[name] = 0
        self.flights[name] = (request, self.components[name].advance(request))

    def complete(self, name: str) -> None:
        request, result = self.flights.pop(name)
        duration = None
        if request.measured:
            duration = self.call_duration.pop(name)
            assert self.elapsed.pop(name) <= duration
        charge = self.network.settle(request.execution, measured=request.measured)
        component = self.components[name]
        correct = getattr(component, "correct", None)
        if isinstance(component, Sloppy) and correct is not None:
            # A sabotaged result is refused and changes nothing; then the
            # corrected result commits.
            component.correct = None
            before = self.scheduler.state(include_flights=True)
            sizes = self._journal_sizes()
            try:
                self.scheduler.accept(
                    name, result, measured_duration=duration, charge=charge
                )
            except ReturnViolation as error:
                self.violations.append(error)
            else:
                raise AssertionError(f"sabotaged result of {name} was accepted")
            after_state = self.scheduler.state(include_flights=True)
            for key in ("components", "pending_ends", "unsettled", "feed"):
                if key == "components":
                    a = cast(dict[str, dict[str, object]], before[key])
                    b = cast(dict[str, dict[str, object]], after_state[key])
                    a = {
                        n: {k: v for k, v in c.items() if k != "violations"}
                        for n, c in a.items()
                    }
                    b = {
                        n: {k: v for k, v in c.items() if k != "violations"}
                        for n, c in b.items()
                    }
                    assert a == b, name
                else:
                    assert before[key] == after_state[key], (name, key)
            assert before.get("flights") == after_state.get("flights")
            assert sizes == self._journal_sizes()
            self.refusals_checked += 1
            result = correct
        try:
            commit = self.scheduler.accept(
                name, result, measured_duration=duration, charge=charge
            )
        except ReturnViolation as error:
            self.violations.append(error)
            if self.stop_on_violation:
                self.scheduler.fail(name, error.kind.value)
            return
        if isinstance(component, Sloppy):
            component.committed(result)
        self.to_initialize.extend(commit.added)

    def _journal_sizes(self) -> tuple[int, ...]:
        j = self.scheduler.journal
        return (
            len(j.batches),
            len(j.outputs),
            len(j.drops),
            len(j.ends),
            len(j.dynamic_instances),
        )

    def initialize(self, index: int = 0) -> None:
        added = self.to_initialize.pop(index)
        component = self.attach(self.dynamic_instances[added.group](added))
        self.components[added.instance] = component
        self.scheduler.initialize_instance(
            added.instance, component.initialize(added.add_time)
        )

    def restore(self) -> None:
        """Continue on a new engine restored from this engine's framework state."""
        state = self.scheduler.state()
        canonical_bytes(state)  # a portable value
        restored = Scheduler.from_state(self.spec, state)
        assert restored.state() == state
        self.journals.append(self.scheduler.journal)
        self.scheduler = restored
        self.restores += 1

    def journal(self) -> Journal:
        """Every record of the run, across restores."""
        merged = Journal()
        for journal in [*self.journals, self.scheduler.journal]:
            merged.batches.extend(journal.batches)
            merged.outputs.extend(journal.outputs)
            merged.drops.extend(journal.drops)
            merged.ends.extend(journal.ends)
            merged.dynamic_instances.extend(journal.dynamic_instances)
            merged.cuts.extend(journal.cuts)
        return merged


class Sloppy:
    """A component wrapper that sometimes returns a result the checks refuse.

    It keeps the correct result in `correct`; the executor checks that the
    refusal changed nothing and then accepts the correct one.
    """

    def __init__(self, inner: Component, seed: int, chance: float = 0.3) -> None:
        self.inner = inner
        self.rng = random.Random(seed)
        self.chance = chance
        self.correct: Result | None = None
        self.request_ids: list[str] = []  # the sender's open requests (S3 3.4)
        self.sabotaged = 0

    def initialize(self, t0: int) -> list[TimerSet]:
        return self.inner.initialize(t0)

    def advance(self, request: CallRequest) -> Result:
        answered = {i.reply_to for i in request.inputs if i.reply_to is not None}
        self.request_ids = [r for r in self.request_ids if r not in answered]
        result = self.inner.advance(request)
        if request.measured or request.batch_position is None:
            return result
        if self.rng.random() >= self.chance:
            return result
        bad = self._sabotage(request, result)
        if bad is None:
            return result
        self.correct = result
        self.sabotaged += 1
        return bad

    def _sabotage(self, request: CallRequest, result: Result) -> Result | None:
        assert request.batch_position is not None and result.t_end is not None
        t_b = request.batch_position.t_ticks
        options: list[Result] = []
        if t_b > 0:
            options.append(_replace_result(result, t_end=t_b - 1))
        if result.outputs and request.bound is not None and request.bound > t_b:
            options.append(_replace_result(result, t_end=request.bound))
        request_port = next(
            (o.port for o in result.outputs if o.request_id is not None), None
        )
        if request_port is not None and self.request_ids:
            reused = Output(request_port, "again", request_id=self.request_ids[0])
            options.append(_replace_result(result, outputs=(*result.outputs, reused)))
        twice = TimerSet("dup", result.t_end + 1)
        options.append(_replace_result(result, timers=(*result.timers, twice, twice)))
        return self.rng.choice(options)

    def committed(self, result: Result) -> None:
        self.request_ids += [o.request_id for o in result.outputs if o.request_id]


def _replace_result(result: Result, **changes: object) -> Result:
    fields: dict[str, object] = {
        "t_end": result.t_end,
        "outputs": result.outputs,
        "timers": result.timers,
        "cancel": result.cancel,
        "wake_on": result.wake_on,
        "end": result.end,
    }
    fields.update(changes)
    return Result(**fields)  # type: ignore[arg-type]


def start(
    spec: ScheduleSpec,
    components: Mapping[str, Component],
    dynamic_instances: Mapping[str, Callable[[InstanceAdded], Component]] | None = None,
    durations: Mapping[str, Sequence[int]] | None = None,
    measured_duration: Callable[[str, CallRequest], int] | None = None,
    timebase: int = 10,
) -> Executor:
    """An executor with each component initialized at the run's start time.

    `durations` is the recorded duration table of measured components, in ticks,
    one per call in call order (S4 4.18). `timebase` converts network time.
    """
    initial = {name: c.initialize(spec.start_time) for name, c in components.items()}
    executor = Executor(
        spec,
        Scheduler(spec, initial),
        dict(components),
        dynamic_instances or {},
        durations={name: list(d) for name, d in (durations or {}).items()},
        measured_duration=measured_duration,
        network=NetworkDouble(timebase),
    )
    for component in components.values():
        executor.attach(component)
    return executor


def _choose_bound(
    rng: random.Random, batch: Position, limit: Position | None
) -> Position | None:
    low = after(batch)
    if limit is None:
        choice = rng.randrange(4)
        if choice == 0:
            return None
        return Position(batch.t_ticks + rng.randrange(0, 40), rng.randrange(0, 3))
    if limit <= low:
        return limit
    choice = rng.randrange(4)
    if choice == 0:
        return low
    if choice == 1:
        return limit
    t = rng.randint(low.t_ticks, limit.t_ticks)
    candidate = Position(t, rng.randrange(0, 4))
    return max(low, min(candidate, limit))


def drive(
    executor: Executor,
    *,
    seed: int | None = None,
    workers: int | None = None,
    bounds: BoundMode = "max",
    eager: EagerPolicy | None = None,
    restore: float = 0.0,
    max_steps: int = 200_000,
) -> Executor:
    """Run to the end. With a seed, dispatch and completion orders are random.

    `eager` makes eager calls with random bounds up to the policy's choice when a
    worker is free; `restore` is the chance, at each point without calls in
    flight, of continuing on an engine restored from the framework state.

    Asserts progress (S4 4.7.1): whenever no call is in flight and no framework
    event is due, some component is callable.
    """
    rng = random.Random(0 if seed is None else seed)
    if workers is None:
        workers = 1 + rng.randrange(4) if seed is not None else 1
    for _ in range(max_steps):
        executor.settle()
        scheduler = executor.scheduler
        if scheduler.end is not None:
            return executor
        idle = not executor.flights and not executor.to_initialize
        if restore and idle and rng.random() < restore:
            executor.restore()
            scheduler = executor.scheduler
        for name in executor.elapsed:
            # Wall time passes for measured calls in flight, never beyond d.
            cap = executor.call_duration[name]
            executor.elapsed[name] = min(cap, executor.elapsed[name] + rng.randrange(3))
        ready = [
            n for n in scheduler.callable(executor.elapsed) if n not in executor.flights
        ]
        busy = len(executor.flights) + len(executor.to_initialize)
        if eager is not None and busy < workers and rng.random() < 0.5:
            chosen = eager.select(scheduler.eager_candidates(executor.elapsed))
            if chosen:
                name, limit = rng.choice(chosen)
                tau = scheduler.tau(name)
                low = Position(tau.t_ticks, tau.microstep + 1)
                t = rng.randint(tau.t_ticks, limit.t_ticks)
                bound = max(low, min(Position(t, rng.randrange(3)), limit))
                executor.eager(name, bound)
                continue
        if not ready and busy == 0:
            raise AssertionError(
                "deadlock: nothing callable, nothing in flight, run not ended"
            )
        start_call = (
            bool(ready) and busy < workers and (busy == 0 or rng.random() < 0.6)
        )
        if seed is None:
            start_call = bool(ready) and busy == 0
        if start_call:
            name = rng.choice(ready) if seed is not None else ready[0]
            bound: Position | None | Bound = Bound.DEFAULT
            if (
                bounds != "max"
                and scheduler.declaration(name).duration is DurationSource.DECLARED
            ):
                batch = scheduler.next_event(name)
                assert batch is not None
                limit = scheduler.bound_limit(name, executor.elapsed)
                bound = (
                    after(batch)
                    if bounds == "min"
                    else _choose_bound(rng, batch, limit)
                )
            executor.call(name, bound)
            continue
        if busy == 0:
            continue
        options: list[tuple[str, object]] = [("call", n) for n in executor.flights]
        options += [("init", i) for i in range(len(executor.to_initialize))]
        kind, target = rng.choice(options) if seed is not None else options[0]
        if kind == "call":
            executor.complete(cast(str, target))
        else:
            executor.initialize(cast(int, target))
    raise AssertionError("the run did not end within max_steps")


# Vector cases ---------------------------------------------------------------------


def executor_from_case(case: Mapping[str, object]) -> Executor:
    """An executor for a ``run`` case: lock, behaviours, members and durations."""
    lock = cast(Mapping[str, object], case["lock"])
    spec = spec_from_json(lock)
    behaviours = cast(Mapping[str, Mapping[str, object]], case["behaviours"])
    groups = cast(Mapping[str, Mapping[str, object]], case.get("dynamic_instances", {}))
    timebase = cast(int, lock.get("timebase", 10))

    def member_factory(
        data: Mapping[str, object],
    ) -> Callable[[InstanceAdded], Component]:
        return lambda added: table_component(data, timebase)

    executor = start(
        spec,
        {name: table_component(data, timebase) for name, data in behaviours.items()},
        {group: member_factory(data) for group, data in groups.items()},
        cast(Mapping[str, Sequence[int]], case.get("durations", {})),
        timebase=timebase,
    )
    executor.stop_on_violation = bool(case.get("stop_on_violation", True))
    return executor


def run_schedule(executor: Executor, schedule: Sequence[Sequence[object]]) -> None:
    """Apply explicit operations: ``["call", name, bound?]``, ``["accept", name]``,
    ``["init", instance]``; framework events are processed before each one."""
    for operation in schedule:
        executor.settle()
        match list(operation):
            case ["call", str(name)]:
                executor.call(name)
            case ["call", str(name), bound]:
                executor.call(name, optional_position(bound))
            case ["accept", str(name)]:
                executor.complete(name)
            case ["drive_except", list(names)]:
                _drive_except(executor, [cast(str, n) for n in names])
            case ["init", str(instance)]:
                index = [a.instance for a in executor.to_initialize].index(instance)
                executor.initialize(index)
            case other:
                raise AssertionError(f"unknown operation {other!r}")


def _drive_except(executor: Executor, excluded: Sequence[str]) -> None:
    """Run in the sequential order, never calling the `excluded` components."""
    scheduler = executor.scheduler
    while scheduler.end is None:
        executor.settle()
        if scheduler.end is not None:
            return
        if executor.flights:
            executor.complete(next(iter(executor.flights)))
            continue
        if executor.to_initialize:
            executor.initialize()
            continue
        ready = [n for n in scheduler.callable() if n not in excluded]
        if not ready:
            return
        executor.call(ready[0])


def summary(
    executor: Executor, *, record: bool = False, busy: bool = False
) -> dict[str, object]:
    """The compact, position-ordered trajectory pinned by the run vectors.

    Batches leave out the SDK's completion timers, which exist only under some
    bounds; a component's own timers stay.

    With `record`, also the bound-dependent parts of the end record (final τ,
    components that ran past the end, outputs after it), which only a vector
    with an explicit schedule pins. With `busy`, cuts also give `busy_until` for a
    component that a busy call carried past the cut (S4 4.11.1 item 2).
    """
    scheduler = executor.scheduler
    end = scheduler.end
    trajectory = Trajectory.of(executor.journal(), end)
    result: dict[str, object] = {
        "batches": [
            [
                b.component,
                pair(b.position),
                [name for name, _ in b.timers if not is_step_timer(name)],
                [
                    [i.sender, pair(i.origin), pair(i.effective), i.value, i.reply_to]
                    for i in b.inputs
                ],
            ]
            for b in trajectory.batches
            # The SDK's completion timers exist only under some bounds (S4 4.14).
            if b.inputs or any(not is_step_timer(name) for name, _ in b.timers)
        ],
        "outputs": [
            [o.sender, pair(o.position), o.port, o.value]
            + ([] if o.receiver is None else [o.receiver])
            for o in trajectory.outputs
        ],
        "ends": [[e.component, pair(e.position), e.outcome] for e in trajectory.ends],
        "drops": [[d.receiver, pair(d.effective), d.reason] for d in trajectory.drops],
        "dynamic_instances": [
            [p.requester, pair(p.position), p.kind, p.instance, p.outcome]
            for p in trajectory.dynamic_instances
        ],
        "cuts": [
            [
                cut.time,
                {
                    name: {
                        "timers": [
                            [t[0], pair(t[2])]
                            for t in c.timers
                            if not is_step_timer(t[0])
                        ],
                        "steps": [pair(t[2]) for t in c.timers if is_step_timer(t[0])],
                        "status": c.status,
                        "pending": [pair(e) for _, e in c.pending],
                        "held": [pair(e) for _, e in c.held],
                    }
                    | (
                        {"busy_until": c.busy_until}
                        if busy and c.busy_until is not None
                        else {}
                    )
                    for name, c in sorted(cut.components.items())
                },
            ]
            for cut in trajectory.cuts
        ],
        "end": None
        if end is None
        else [
            [e.condition, pair(e.position), e.component, e.outcome] for e in end.ends
        ],
        "violations": {} if end is None else dict(sorted(end.violations.items())),
    }
    if record and end is not None:
        result["final_tau"] = {
            name: pair(tau) for name, tau in sorted(end.final_tau.items())
        }
        result["ran_past"] = list(end.ran_past)
        result["after_end"] = [
            [sender, pair(at), emission] for sender, at, emission in end.after_end
        ]
    return result


def run_case(case: Mapping[str, object], seed: int | None = None) -> dict[str, object]:
    """Run a ``run`` case once and summarize it.

    A case with a ``schedule`` applies it first and then finishes in the
    sequential order; its summary includes the end record's bound-dependent parts.
    """
    executor = executor_from_case(case)
    busy = "busy" in cast(list[str], case.get("pins", []))
    schedule = cast(list[list[object]] | None, case.get("schedule"))
    if schedule is not None:
        run_schedule(executor, schedule)
        drive(executor)
        return summary(executor, record=True, busy=busy)
    bounds = cast(str, case.get("bounds", "max"))
    drive(executor, seed=seed, bounds=bounds if seed is not None else "max")
    return summary(executor, busy=busy)


def safe_time_case(case: Mapping[str, object]) -> dict[str, object]:
    """Evaluate a ``safe_time`` case: starts, S_j and its terms, bounds, callables.

    Nodes give their declarations, their non-held items as ``{position, floor}``,
    an optional call in flight ``{batch, floor, measured?, elapsed?}`` and
    whether held inputs remain held (``holding``).
    """
    nodes: dict[str, NodeView] = {}
    data_by_name = cast(Mapping[str, Mapping[str, object]], case["nodes"])
    items_by_name: dict[str, list[Position]] = {}
    for name, data in data_by_name.items():
        lookahead = cast(int, data.get("lookahead", 0))
        items = [
            (position(i["position"]), cast(int, i["floor"]))
            for i in cast(list[Mapping[str, object]], data.get("items", []))
        ]
        items_by_name[name] = [p for p, _ in items]
        flight = cast(Mapping[str, object] | None, data.get("in_flight"))
        batch = None
        measured_batch = None
        elapsed = 0
        flight_position = None
        if flight is not None:
            flight_position = position(flight["batch"])
            if flight.get("measured"):
                measured_batch = flight_position
                elapsed = cast(int, flight.get("elapsed", 0))
            else:
                batch = (flight_position, cast(int, flight["floor"]))
        nodes[name] = NodeView(
            name=name,
            lookahead=lookahead,
            sampled=cast(int | None, data.get("sampled")),
            start=start_position(
                items,
                batch=batch,
                measured_batch=measured_batch,
                elapsed=elapsed,
                lookahead=lookahead,
            ),
            next_event=earliest(*(p for p, _ in items)),
            in_flight_batch=flight_position,
            run_ending=cast(bool, data.get("run_ending", False)),
            cap=optional_position(data.get("cap")),
        )
    edges: dict[str, set[str]] = {}
    for sender, receiver in cast(list[list[str]], case.get("edges", [])):
        edges.setdefault(sender, set()).add(receiver)
    view = GraphView(
        nodes=nodes,
        edges={k: frozenset(v) for k, v in edges.items()},
        virtual=tuple(
            VirtualInstance(
                cast(str, v["name"]),
                cast(str, v["requester"]),
                frozenset(cast(list[str], v["receivers"])),
            )
            for v in cast(list[Mapping[str, object]], case.get("virtual", []))
        ),
        framework=optional_position(case.get("framework")),
        removers={
            k: tuple(v)
            for k, v in cast(Mapping[str, list[str]], case.get("removers", {})).items()
        },
    )
    result: dict[str, object] = {"start": {}, "S": {}, "paths": {}, "X": {}, "R": {}}
    bounds: dict[str, object] = {}
    ready: list[str] = []
    for name in sorted(nodes):
        terms = safe_time(view, name)
        cast(dict[str, object], result["start"])[name] = pair(nodes[name].start)
        cast(dict[str, object], result["S"])[name] = pair(terms.value)
        cast(dict[str, object], result["paths"])[name] = pair(terms.paths)
        cast(dict[str, object], result["X"])[name] = pair(terms.run_end)
        cast(dict[str, object], result["R"])[name] = pair(terms.removal)
        next_event = nodes[name].next_event
        data = data_by_name[name]
        if next_event is not None and data.get("in_flight") is None:
            if before(next_event, terms.value):
                ready.append(name)
                bounds[name] = (
                    None
                    if data.get("duration") == "measured"
                    else pair(
                        call_bound(
                            terms.value,
                            next_event,
                            items_by_name[name],
                            holding=bool(data.get("holding", False)),
                            routes=bool(data.get("routes", False)),
                        )
                    )
                )
    result["bound"] = bounds
    result["callable"] = ready
    return result


def order_case(case: Mapping[str, object]) -> list[str]:
    """Evaluate an ``order`` case: the senders of one tie group in batch order."""
    setting = _order(case["setting"])
    return sender_order(
        setting,
        cast(str, case["receiver"]),
        position(case["position"]),
        cast(list[str], case["senders"]),
    )


def change_case(case: Mapping[str, object]) -> list[dict[str, object]]:
    """Evaluate a ``change`` case: run a schedule, then check injections (4.11.3)."""
    executor = executor_from_case(case)
    run_schedule(executor, cast(list[list[object]], case["schedule"]))
    executor.settle()
    cut = executor.scheduler.cut_state()
    results: list[dict[str, object]] = []
    for check in cast(list[Mapping[str, object]], case["checks"]):
        outcome = check_injection(
            cut, cast(str, check["instance"]), cast(int, check["time"])
        )
        results.append(
            {
                "position": pair(outcome.position),
                "admissible": outcome.admissible,
                "earliest_time": outcome.earliest_time,
                "conflicts": [
                    [c.component, c.term, pair(c.position)] for c in outcome.conflicts
                ],
            }
        )
    return results
