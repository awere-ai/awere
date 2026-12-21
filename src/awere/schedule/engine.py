"""The deterministic scheduling engine of framework contract 1.0 (spec S4).

`Scheduler` holds the framework state of one logical run: components with their
τ, timer tables, pending and held inputs and calls in flight; connections;
framework events; dynamic instances; message limits. It does no I/O and starts no
threads. A driver asks which components are callable, builds calls, hands the
requests to components and gives the results back in any order:

    while scheduler.end is None:
        while scheduler.step_framework():
            pass
        for name in scheduler.callable():
            request = scheduler.build_call(name)
            ...  # run the component, later:
            scheduler.accept(name, result)

The trajectory (`Scheduler.trajectory`) does not depend on that order, on the
bounds chosen or on the eager-advance policy (S4 4.14).

Measured components are supported only as far as safe time and a recorded
duration go (S4 4.6.2, 4.8): the driver passes the elapsed wall time `w` of calls
in flight and the duration `d` of each result. Measurement itself, real-time
runs, the wire protocol, persistence, retries and catch-up belong to the runtime.
"""

from __future__ import annotations

import heapq
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from typing import cast

from awere.base.recording_positions import ListPosition, advance_position
from awere.logical_time.position import Position, after
from awere.schedule.changes import ChangeCheck, CutState, check_change
from awere.schedule.model import (
    FRAMEWORK_SENDER,
    INSTANCE,
    CallRequest,
    ComponentDecl,
    Connection,
    DynamicGroup,
    EarlyInput,
    End,
    Objects,
    Output,
    PortKind,
    Result,
    ReturnViolation,
    SchedulerError,
    SchedulerInvariantError,
    ScheduleSpec,
    TimerSet,
    TimerView,
    ViolationKind,
    WakeOn,
    WakeOnReplies,
    WakeOnTimers,
)
from awere.schedule.order import (
    eager_execution_id,
    execution_id,
    input_id,
    order_inputs,
)
from awere.schedule.policy import EagerCandidate
from awere.schedule.records import (
    DRAINING_CONDITIONS,
    BatchRecord,
    ComponentCut,
    ComponentEndRecord,
    CutRecord,
    DropRecord,
    DynamicInstanceRecord,
    EndRecord,
    Journal,
    OutputRecord,
    RunEnd,
    Trajectory,
)
from awere.schedule.safetime import (
    GraphView,
    NodeView,
    Pos,
    SafeTime,
    VirtualInstance,
    before,
    call_bound,
    earliest,
    emission_bounds,
    item_lower_bound,
    safe_time,
    sample,
    start_position,
)
from awere.schedule.state import (
    NO_CALL,
    ComponentState,
    FeedOutput,
    Flight,
    FrameworkState,
    InputItem,
    LastCall,
    PendingEnd,
    Status,
    TimerItem,
    decode_state,
    encode_state,
    holds,
    ordered_inputs,
    state_document,
    wake_text,
)


class Bound(Enum):
    """`DEFAULT` asks `build_call` for the largest legal bound."""

    DEFAULT = "default"


@dataclass(frozen=True, slots=True)
class InstanceAdded:
    """An instance the driver must initialize (`Scheduler.initialize_instance`).

    `initialize` is called at the add time `add_time`; timers at that time take
    the position (p.t, p.m + 1) (S3 3.8).
    """

    instance: str
    group: str
    name: str
    config: object
    add_time: int


@dataclass(frozen=True, slots=True)
class Commit:
    """What `accept` committed: the positions it used and dynamic instances to initialize."""

    component: str
    t_end: int
    position: Position
    tau: Position
    outputs: tuple[OutputRecord, ...]
    added: tuple[InstanceAdded, ...]
    ended: bool


@dataclass(frozen=True, slots=True)
class FrameworkEvent:
    """A framework event processed by `step_framework` (S4 4.7.1)."""

    kind: str
    position: Position | None


def _run_end(end: PendingEnd) -> RunEnd:
    return RunEnd(end.condition, end.position, end.component, end.outcome, end.reason)


def _instance_group(name: str) -> str | None:
    """The group of a name of the form `<group>-N`, or None. N is a positive
    integer in plain decimal, as `_mint` writes it."""
    head, _, count = name.rpartition("-")
    if (
        not head
        or not count.isascii()
        or not count.isdecimal()
        or count.startswith("0")
    ):
        return None
    return head


def _dynamic_instance_request(
    value: object,
) -> tuple[str, Mapping[str, object]] | None:
    """Parse a request value of `awere.dynamic-instances`."""
    if not isinstance(value, Mapping):
        return None
    if not isinstance(value.get("reference", ""), str):
        return None
    kind = value.get("kind")
    if kind == "add":
        if not isinstance(value.get("group"), str):
            return None
        if not isinstance(value.get("name", ""), str):
            return None
        return "add", value
    if kind == "remove":
        if not isinstance(value.get("instance"), str):
            return None
        if not isinstance(value.get("reason", ""), str):
            return None
        return "remove", value
    return None


class Scheduler:
    """The scheduling engine of one logical run (S4 4.5-4.7, 4.11-4.13).

    Dynamic removals and the release of parked outputs are settled in one of two ways
    (`records_settles`). Standalone scheduling settles implicitly by safe time.
    A journal fold settles at explicit events: the live fold chooses them with `decide_settle`, and
    replay applies the recorded lists with `apply_settle`, without safe times (S7
    7.8.1, S7B 7B.5).

    Args:
        spec: the lock's components, connections and settings.
        initial_timers: the timers each instance's `initialize` returned.
        journal_fold: a journal fold (`attempt.fold`) drives this engine, rather
            than a standalone driver.

    Raises:
        SchedulerError: if the spec is inconsistent, for example a connection to
            an unknown instance or fan-out on a request port.
    """

    def __init__(
        self,
        spec: ScheduleSpec,
        initial_timers: Mapping[str, Iterable[TimerSet]] | None = None,
        *,
        journal_fold: bool = False,
    ) -> None:
        self._spec = spec
        self._journal_fold = journal_fold
        self._recording_positions: dict[str, ListPosition] = {}
        self._components: dict[str, ComponentState] = {}
        start = Position(spec.start_time, 0)
        for decl in spec.instances:
            if decl.name in self._components:
                raise SchedulerError(f"instance {decl.name!r} is declared twice")
            self._components[decl.name] = ComponentState(
                decl, Status.LIVE, start, last_call=NO_CALL
            )
        self._connections: list[Connection] = []
        self._outgoing: dict[tuple[str, str], list[Connection]] = {}
        self._routes: dict[tuple[str, str, str], list[Connection]] = {}
        """Connections by sender, port and receiver. Retired connections are derived
        from the group declaration and mint counter, rather than retained forever."""
        for connection in spec.connections:
            for name in (connection.sender, connection.receiver):
                if name not in self._components:
                    raise SchedulerError(f"connection names unknown instance {name!r}")
            self._connect(connection)
        self._groups: dict[str, DynamicGroup] = {}
        for group in spec.dynamic_instances:
            if group.id in self._groups:
                raise SchedulerError(
                    f"dynamic-instance group {group.id!r} is declared twice"
                )
            if len(group.managers) != 1:
                # exactly one authorized requester per group, so
                # that max_instances, removals and instance ids follow one manager's
                # commits and never the order of other components' calls.
                raise SchedulerError(
                    f"dynamic-instance group {group.id!r} names"
                    f" {len(group.managers)} managers; it needs exactly one"
                )
            self._groups[group.id] = group
            for requester in group.managers:
                decl = self._decl(requester)
                for kind in (
                    PortKind.DYNAMIC_INSTANCE_REQUEST,
                    PortKind.DYNAMIC_INSTANCE_REPLY,
                ):
                    if decl.port_of(kind) is None:
                        raise SchedulerError(
                            f"dynamic-instance manager {requester!r} declares no"
                            f" {kind.value} port"
                        )
        self._check_request_routes(spec)
        self._instance_ports: dict[tuple[str, str], set[str]] = {}
        """The groups whose dynamic instances a sender's output port reaches."""
        for group in spec.dynamic_instances:
            for c in group.connections:
                if c.receiver == INSTANCE and c.sender != INSTANCE:
                    self._instance_ports.setdefault((c.sender, c.out_port), set()).add(
                        group.id
                    )
        self._added: dict[str, int] = dict.fromkeys(self._groups, 0)
        self._dynamic_instances: list[str] = []
        self._feed: dict[tuple[str, str], list[FeedOutput]] = {
            (c.sender, c.out_port): []
            for group in spec.dynamic_instances
            for c in group.connections
            if c.receiver == INSTANCE and c.sender != INSTANCE
        }
        self._unsettled: list[tuple[Position, str, int]] = []
        """Committed output keys above the frontier, a heap (`_evaluate_limits`)."""
        self._limit_counts: dict[str, int] = {}
        self._output_index: dict[tuple[Position, str, int], int] = {}
        self._changes = 0
        self._checkpoints = sorted(set(spec.checkpoints))
        self._injections = sorted(
            enumerate(spec.injections), key=lambda pair: (pair[1].position, pair[0])
        )
        self._pending_ends: list[PendingEnd] = []
        self._journal = Journal()
        self._latest_end: Position | None = None
        """The latest component `end` since this engine was created or restored."""
        self._end: EndRecord | None = None
        self._last_event: Pos = None
        self._parking: list[InputItem] | None = None
        """While set, `_deliver` parks inputs here (`ComponentState.parked`)."""
        for name, timers in (initial_timers or {}).items():
            component = self._component(name)
            self._distinct_timers(component, timers)
            for timer in timers:
                self._initial_timer(component, timer, start.t_ticks, start)

    # Construction helpers --------------------------------------------------------

    def _connect(self, connection: Connection) -> None:
        self._connections.append(connection)
        key = (connection.sender, connection.out_port)
        self._outgoing.setdefault(key, []).append(connection)
        route = (*key, connection.receiver)
        self._routes.setdefault(route, []).append(connection)

    def _check_request_routes(self, spec: ScheduleSpec) -> None:
        """Enforce S3 3.4 also when constructing a scheduler directly."""
        widths: Counter[tuple[str, str]] = Counter()
        for group in (None, *spec.dynamic_instances):
            requests: Counter[tuple[str, str]] = Counter()
            replies: dict[tuple[str, str], list[str]] = {}
            for c in spec.connections if group is None else group.connections:
                if group is not None and c.sender == INSTANCE:
                    decl, sender = group.instance, f"group {group.id}"
                else:
                    decl, sender = self._decl(c.sender), c.sender
                kind = decl.port_kind(c.out_port)
                if kind is PortKind.REQUEST:
                    key = (sender, c.out_port)
                    widths[key] += (
                        group.max_instances
                        if group is not None and c.receiver == INSTANCE
                        else 1
                    )
                    if widths[key] > 1:
                        raise SchedulerError(
                            f"request port {sender}.{c.out_port} has fan-out"
                        )
                    requests[c.sender, c.receiver] += 1
                elif kind is PortKind.REPLY:
                    replies.setdefault((c.receiver, c.sender), []).append(c.out_port)
            for requester, replier in sorted(requests.keys() - replies.keys()):
                raise SchedulerError(
                    f"requests from {requester} to {replier} have no reply connection back"
                )
            for pair, ports in replies.items():
                requester, replier = pair
                if pair not in requests:
                    raise SchedulerError(
                        f"reply port of {replier} connects to {requester}, which sends it no"
                        " requests"
                    )
                if len(ports) != requests[pair] or len(set(ports)) != len(ports):
                    raise SchedulerError(
                        f"requests from {requester} to {replier} need distinct reply ports"
                    )

    def _decl(self, name: str) -> ComponentDecl:
        return self._component(name).decl

    def _retired_group(self, name: str) -> DynamicGroup | None:
        if name in self._components:
            return None
        group_id = _instance_group(name)
        if group_id in self._groups:
            number = name.rpartition("-")[2]
            counter = str(self._added[group_id])
            if (len(number), number) <= (len(counter), counter):
                return self._groups[group_id]
        return None

    def _component(self, name: str) -> ComponentState:
        try:
            return self._components[name]
        except KeyError:
            raise SchedulerError(f"unknown instance {name!r}") from None

    @staticmethod
    def _distinct_timers(component: ComponentState, timers: Iterable[TimerSet]) -> None:
        """An `initialize` result sets each timer id once (S4 4.5.4, timer table
        item 1; S7B 7B.5 the fresh state)."""
        seen: set[str] = set()
        for timer in timers:
            if timer.id in seen:
                raise ReturnViolation(
                    component.name,
                    ViolationKind.DUPLICATE_TIMER_ID,
                    f"initial timer {timer.id!r} set twice",
                )
            seen.add(timer.id)

    def _initial_timer(
        self, component: ComponentState, timer: TimerSet, t0: int, at_t0: Position
    ) -> None:
        if timer.at < t0:
            raise ReturnViolation(
                component.name,
                ViolationKind.TIMER_BEFORE_T_END,
                f"initial timer {timer.id!r} at {timer.at} is before {t0}",
            )
        position = at_t0 if timer.at == t0 else Position(timer.at, 0)
        component.timers[timer.id] = TimerItem(timer.id, timer.at, position, timer.at)

    # Mode -------------------------------------------------------------

    @property
    def journal_fold(self) -> bool:
        """Whether a journal fold drives this engine (the constructor's argument)."""
        return self._journal_fold

    @property
    def records_settles(self) -> bool:
        """Whether removals and parked releases are settled only at explicit settle
        events (`decide_settle`, `apply_settle`): under a journal fold. Otherwise every operation settles them implicitly."""
        return self._journal_fold

    def record_answer(self, cursor: str, position: int) -> None:
        """Fold the selected index into the reply list's consumed entries."""
        try:
            self._recording_positions[cursor] = advance_position(
                self._recording_positions.get(cursor, 0), position
            )
        except ValueError as error:
            raise SchedulerError(
                f"duplicate recording selection for {cursor}"
            ) from error

    # Queries ----------------------------------------------------------------------

    @property
    def end(self) -> EndRecord | None:
        """The end record once the run has ended."""
        return self._end

    @property
    def components(self) -> tuple[str, ...]:
        """Every instance, including dynamic instances, in name order."""
        return tuple(sorted(self._components))

    def declaration(self, name: str) -> ComponentDecl:
        """The declarations of an instance or dynamic instance."""
        return self._decl(name)

    def last_calls(self) -> dict[str, LastCall | None]:
        """Last committed calls, including known uncalled instances."""
        return {name: state.last_call for name, state in self._components.items()}

    def inherit_last_calls(self, last: Mapping[str, LastCall | None]) -> None:
        """Supply call history omitted by the portable scheduler state."""
        for name, state in self._components.items():
            state.last_call = last.get(name)

    def status(self, name: str) -> Status:
        if self._retired_group(name) is not None:
            return Status.REMOVED
        return self._component(name).status

    def tau(self, name: str) -> Position:
        """τ_j (S4 4.1)."""
        return self._component(name).tau

    def next_event(self, name: str) -> Pos:
        """N_j (S4 4.1); None is ∞."""
        component = self._component(name)
        if component.status is not Status.LIVE:
            return None
        return component.next_event()

    def in_flight(self) -> tuple[str, ...]:
        """Components with a call in flight, in name order."""
        return tuple(
            name for name, c in sorted(self._components.items()) if c.flight is not None
        )

    def initializing(self) -> tuple[str, ...]:
        """Added dynamic instances whose `initialize` has not been given yet."""
        return tuple(
            name
            for name, c in sorted(self._components.items())
            if c.status is Status.INITIALIZING
        )

    def view(self, elapsed: Mapping[str, int] | None = None) -> GraphView:
        """The safe-time view of the current state (S4 4.6).

        `elapsed` gives the wall time w, in ticks rounded down, of measured calls in
        flight (4.6.2).
        """
        elapsed = elapsed or {}
        nodes: dict[str, NodeView] = {}
        for name, component in self._components.items():
            if (
                component.status not in (Status.LIVE, Status.INITIALIZING)
                and not component.parked
            ):
                # Ended and removed components leave the graph, but for outputs
                # they have parked (`_decide_releases`, `_apply_releases`).
                continue
            flight = component.flight
            nodes[name] = NodeView(
                name=name,
                lookahead=component.decl.lookahead,
                sampled=component.decl.sampled,
                start=self._start(component, elapsed),
                next_event=self.next_event(name),
                in_flight_batch=None if flight is None else flight.batch,
                run_ending=component.decl.run_ending,
                cap=component.removal_at,
            )
        edges: dict[str, set[str]] = {}
        for connection in self._connections:
            if connection.sender in nodes and connection.receiver in nodes:
                edges.setdefault(connection.sender, set()).add(connection.receiver)
        virtual: list[VirtualInstance] = []
        removers: dict[str, tuple[str, ...]] = {}
        for group in self._groups.values():
            receivers = frozenset(
                c.receiver
                for c in group.connections
                if c.sender == INSTANCE
                and c.receiver != INSTANCE
                and c.receiver in nodes
            )
            for requester in group.managers:
                if requester in nodes:
                    virtual.append(
                        VirtualInstance(
                            f"~{group.id}:{requester}", requester, receivers
                        )
                    )
        for name, component in self._components.items():
            if name in nodes and component.group is not None:
                removers[name] = self._groups[component.group].managers
        return GraphView(
            nodes=nodes,
            edges={sender: frozenset(r) for sender, r in edges.items()},
            virtual=tuple(virtual),
            framework=self._framework_position(),
            removers=removers,
        )

    def _start(self, component: ComponentState, elapsed: Mapping[str, int]) -> Pos:
        """O_i (S4 4.6.1, 4.6.2)."""
        if component.status is Status.INITIALIZING:
            assert component.added_at is not None
            # The instance's initial timers lie at the add position a with floor a.t.
            return after(component.added_at)
        flight = component.flight
        batch = None
        measured_batch = None
        if flight is not None:
            if component.measured:
                measured_batch = flight.batch
            elif flight.batch is not None:
                assert flight.floor is not None
                batch = (flight.batch, flight.floor)
        items = [(t.position, t.floor) for t in component.timers.values()]
        first = component.pending.earliest()
        if first is not None:
            # An input's lb, (t, m + 1) or (t + L, 0), is monotone in its position:
            # the earliest pending input has the least one.
            items.append((first, first.t_ticks + component.decl.lookahead))
        start = start_position(
            items,
            batch=batch,
            measured_batch=measured_batch,
            elapsed=max(elapsed.get(component.name, 0), 0),
            lookahead=component.decl.lookahead,
        )
        # A parked output is an emission at its own position.
        return earliest(start, *(item.origin for item in component.parked))

    def _frontier(self, elapsed: Mapping[str, int] | None = None) -> Pos:
        """`frontier(self.view(elapsed))` without the rest of the view."""
        elapsed = elapsed or {}
        return earliest(
            self._framework_position(),
            *(
                self._start(component, elapsed)
                for component in self._components.values()
                if component.status in (Status.LIVE, Status.INITIALIZING)
                or component.parked
            ),
        )

    def _framework_position(self) -> Pos:
        """F: the earliest framework-scheduled event (S4 4.6.1)."""
        end_time = self._spec.end_time
        return earliest(
            None if end_time is None else Position(end_time, 0),
            Position(self._checkpoints[0], 0) if self._checkpoints else None,
            self._injections[0][1].position if self._injections else None,
            self.pending_end(),
        )

    def pending_end(self) -> Pos:
        """The earliest pending end (S4 4.12.3), or None."""
        return earliest(*(end.position for end in self._pending_ends))

    def safe_time(
        self, name: str, elapsed: Mapping[str, int] | None = None
    ) -> SafeTime:
        """S_j with its terms (S4 4.6.1)."""
        component = self._component(name)
        if component.status not in (Status.LIVE, Status.INITIALIZING):
            raise SchedulerError(f"{name} is {component.status.value}")
        return safe_time(self.view(elapsed), name)

    def callable(
        self,
        elapsed: Mapping[str, int] | None = None,
        *,
        view: GraphView | None = None,
    ) -> tuple[str, ...]:
        """The components with N_j < S_j and no call in flight (S4 4.5.2).

        `view` is `self.view(elapsed)` when the caller has made it for the current
        state, so that `build_call` can use the same one.
        """
        if self._end is not None:
            return ()
        if view is None:
            view = self.view(elapsed)
        result: list[str] = []
        for name, component in sorted(self._components.items()):
            if component.status is not Status.LIVE or component.flight is not None:
                continue
            next_event = component.next_event()
            if next_event is None or self._at_concurrency_limit(component):
                continue
            if before(next_event, safe_time(view, name).value) and self._recording_turn(
                component, next_event, view
            ):
                result.append(name)
        return tuple(result)

    def _recording_turn(
        self, component: ComponentState, batch: Position, view: GraphView
    ) -> bool:
        routes = component.decl.recording_routes
        if not routes:
            return True
        name = component.name
        for other in self._components.values():
            if other.name == name or routes.isdisjoint(other.decl.recording_routes):
                continue
            if other.status is Status.INITIALIZING:
                assert other.added_at is not None
                if (after(other.added_at), other.name) <= (batch, name):
                    return False
            if other.status is not Status.LIVE:
                continue
            if other.flight is not None:
                return False
            earliest_batch = earliest(
                view.nodes[other.name].next_event, safe_time(view, other.name).value
            )
            if earliest_batch is not None and (earliest_batch, other.name) <= (
                batch,
                name,
            ):
                return False
        # The safe-time graph bounds the first emission of a virtual instance
        # at two microsteps after its manager's add output. Its first timer can
        # call it one microstep earlier. Its name is unknown until it is added.
        virtual = [
            node
            for node in view.virtual
            if not routes.isdisjoint(
                self._groups[node.name[1:].split(":", 1)[0]].instance.recording_routes
            )
        ]
        if not virtual:
            return True
        bounds = emission_bounds(view)
        return all(
            (bound := bounds.get(node.name)) is None
            or batch < Position(bound.t_ticks, bound.microstep - 1)
            for node in virtual
        )

    def _at_concurrency_limit(self, component: ComponentState) -> bool:
        """Whether a measured call of `component` would exceed its locked
        `concurrency_limit`: that many measured calls are in flight (S4 4.8 item 7).
        Contention between concurrent calls changes d, so the limit is causal."""
        limit = component.decl.concurrency_limit
        if limit is None:
            return False
        flying = sum(
            1 for c in self._components.values() if c.measured and c.flight is not None
        )
        return flying >= limit

    def bound_limit(self, name: str, elapsed: Mapping[str, int] | None = None) -> Pos:
        """The bound B of a call made now (S4 4.5.3), or None for no bound."""
        component = self._component(name)
        next_event = component.next_event()
        if next_event is None:
            raise SchedulerError(f"{name} has no event")
        return self._bound_limit(
            component, next_event, self.safe_time(name, elapsed).value
        )

    def _bound_limit(
        self, component: ComponentState, next_event: Position, safe: Pos
    ) -> Pos:
        """B for `component` with N_j = `next_event` and S_j = `safe`.

        A declared-duration instance with routes always gets the tightest bound,
        (t_b, m_b + 1), whatever S_j is (S4 4.5.3 item 2, 4.5.6 item 1).
        """
        items = [t.position for t in component.timers.values()]
        later = component.pending.earliest_except(next_event)
        if later is not None:
            items.append(later)
        holding = self._holds_after_batch(component, next_event)
        if component.held and not holding:
            # The batch satisfies `wake_on`: held inputs after it become pending at
            # their own positions, and those are items after the batch.
            items += [i.effective for i in component.held if i.effective > next_event]
        return call_bound(
            safe,
            next_event,
            items,
            holding=holding,
            routes=component.decl.routes and not component.measured,
        )

    def _holds_after_batch(self, component: ComponentState, batch: Position) -> bool:
        """Whether held inputs remain held once the batch at `batch` is formed."""
        if not component.held or component.wake_on is None:
            return False
        return not self._satisfied(component, batch)

    def _satisfied(self, component: ComponentState, batch: Position) -> bool:
        wake_on = component.wake_on
        if wake_on is None:
            return False
        if isinstance(wake_on, WakeOnTimers):
            return any(t.position == batch for t in component.timers.values())
        return any(item.reply_to in wake_on.ids for item in component.pending.at(batch))

    # Calls -----------------------------------------------------------------------

    def build_call(
        self,
        name: str,
        *,
        bound: Position | None | Bound = Bound.DEFAULT,
        elapsed: Mapping[str, int] | None = None,
        view: GraphView | None = None,
    ) -> CallRequest:
        """Hand j its batch at N_j with a bound (S4 4.5.3) and mark it in flight.

        `view` is `self.view(elapsed)` of the current state, when the caller has it
        (from `callable`); otherwise it is made here.

        `bound` may be any position B' with (t_b, m_b + 1) <= B' <= B; by default
        it is B. Measured components get no bound.

        Raises:
            SchedulerError: if j is not callable or the bound is not legal.
        """
        if self._end is not None:
            raise SchedulerError("the run has ended")
        component = self._component(name)
        if component.status is not Status.LIVE or component.flight is not None:
            raise SchedulerError(f"{name} cannot be called now")
        batch = component.next_event()
        if view is None:
            view = self.view(elapsed)
        safe = safe_time(view, name).value
        if batch is None or not before(batch, safe):
            raise SchedulerError(f"{name} is not callable: N={batch}, S={safe}")
        if component.decl.recording_routes:
            if not self._recording_turn(component, batch, view):
                raise SchedulerError(
                    f"{name}: another instance has the recording's next turn"
                )
        if self._at_concurrency_limit(component):
            raise SchedulerError(f"{name}: its concurrency limit is reached")
        if component.measured:
            if bound is not Bound.DEFAULT and bound is not None:
                raise SchedulerError("a measured component gets no bound")
            chosen: Pos = None
        else:
            # The state has not changed since `safe`: the bound uses the same view.
            limit = self._bound_limit(component, batch, safe)
            if bound is Bound.DEFAULT:
                chosen = limit
            else:
                if bound is None:
                    if limit is not None:
                        raise SchedulerError(f"{name}: no bound is above B={limit}")
                elif bound < after(batch) or before(limit, bound):
                    raise SchedulerError(
                        f"{name}: bound {bound} outside the legal range"
                    )
                chosen = bound
        timers = sorted(
            (t for t in component.timers.values() if t.position == batch),
            key=lambda t: t.id,
        )
        for timer in timers:
            del component.timers[timer.id]
        inputs = component.pending.take(batch)
        if component.wake_on is not None:
            satisfied = (
                isinstance(component.wake_on, WakeOnTimers)
                and bool(timers)
                or isinstance(component.wake_on, WakeOnReplies)
                and any(i.reply_to in component.wake_on.ids for i in inputs)
            )
            if satisfied:
                # A matching reply, or a timer batch under `wake_on: timers`,
                # releases the held inputs into this batch (4.5.2 items 1 and 2).
                # An input never takes effect before its own effective position.
                for item in component.held:
                    if item.effective <= batch:
                        item.effective = batch
                        inputs.append(item)
                    else:
                        component.pending.append(item)
                component.held = []
                component.wake_on = None
        floors = [t.floor for t in timers] + [component.floor_of(i) for i in inputs]
        floor = min(floors)
        for item in inputs:
            if item.request_id is not None:
                component.delivered_requests[item.id] = (item.sender, item.request_id)
        ordered = order_inputs(
            inputs,
            setting=component.decl.same_instant_order or self._spec.same_instant_order,
            receiver=name,
            origin=lambda item: item.origin,
            sender=lambda item: item.sender,
            emission=lambda item: item.emission,
        )
        if batch < component.tau:
            raise SchedulerInvariantError(
                f"{name}: batch {batch} before τ {component.tau}"
            )
        execution = execution_id(name, batch)
        request = CallRequest(
            component=name,
            execution=execution,
            t=component.tau.t_ticks,
            bound=None if chosen is None else chosen.t_ticks,
            timers=tuple(TimerView(t.id, t.at) for t in timers),
            inputs=tuple(item.view() for item in ordered),
            batch_position=batch,
            bound_position=chosen,
            measured=component.measured,
        )
        component.flight = Flight(
            request=request,
            batch=batch,
            floor=floor,
            bound=chosen,
            start=batch.t_ticks,
            previous_next=batch,
        )
        self._journal.batches.append(
            BatchRecord(
                component=name,
                position=batch,
                execution=execution,
                timers=tuple((t.id, t.at) for t in timers),
                inputs=tuple(item.record() for item in ordered),
            )
        )
        self._last_event = earliest_max(self._last_event, batch)
        return request

    def eager_candidates(
        self, elapsed: Mapping[str, int] | None = None
    ) -> tuple[EagerCandidate, ...]:
        """Components an eager-advance policy may advance (S4 4.13).

        They are live declared-duration components without routes, with no call in
        flight, no unmet `wake_on`, no event before their safe time, and a safe time
        after τ.
        """
        if self._end is not None:
            return ()
        view = self.view(elapsed)
        result: list[EagerCandidate] = []
        for name, component in sorted(self._components.items()):
            if (
                component.status is not Status.LIVE
                or component.flight is not None
                or component.measured
                or component.decl.routes
                or component.decl.recording_routes
                or component.wake_on is not None
            ):
                continue
            safe = safe_time(view, name).value
            next_event = component.next_event()
            if next_event is not None and before(next_event, safe):
                continue
            limit = earliest(safe, next_event)
            if before(component.tau, limit):
                result.append(
                    EagerCandidate(name, component.tau, safe, next_event, limit)
                )
        return tuple(result)

    def build_eager_call(
        self, name: str, bound: Position, *, elapsed: Mapping[str, int] | None = None
    ) -> CallRequest:
        """A call without a batch (S4 4.13 item 3) with τ_j < `bound` <= min(S_j, N_j)."""
        candidates = {c.name: c for c in self.eager_candidates(elapsed)}
        candidate = candidates.get(name)
        if candidate is None:
            raise SchedulerError(f"{name} cannot be advanced eagerly now")
        if not before(candidate.tau, bound) or before(candidate.limit, bound):
            raise SchedulerError(f"{name}: eager bound {bound} outside the legal range")
        component = self._component(name)
        tau = component.tau
        number = 0
        if component.eager_from is not None and component.eager_from[0] == tau:
            number = component.eager_from[1] + 1
        component.eager_from = (tau, number)
        floors = [t.floor for t in component.timers.values()] + [
            component.floor_of(i) for i in component.pending
        ]
        request = CallRequest(
            component=name,
            execution=eager_execution_id(name, tau, number),
            t=tau.t_ticks,
            bound=bound.t_ticks,
            timers=(),
            inputs=(),
            batch_position=None,
            bound_position=bound,
        )
        component.flight = Flight(
            request=request,
            batch=None,
            floor=min(floors) if floors else None,
            bound=bound,
            start=tau.t_ticks,
            previous_next=candidate.next_event,
        )
        return request

    # Results ---------------------------------------------------------------------

    def accept(
        self,
        name: str,
        result: Result,
        *,
        measured_duration: int | None = None,
        charge: int = 0,
    ) -> Commit:
        """Check a result (S4 4.5.5) and commit it.

        `measured_duration` is d in ticks, rounded up, for a measured component.
        `charge` is the network time of the call in ticks (S4 4.5.6,
        `awere.schedule.network`): C for a declared-duration call, which then ends at
        t_e = r + C, and R for a measured one, which ends at s + max(d + R, L). Only
        a call with a batch of an instance with routes has one. The checks apply to
        the reported `t_end` r, before the charge.

        Raises:
            ReturnViolation: if a check fails; nothing is committed and the call
                stays in flight, and the violation is counted for the end record.
            SchedulerError: if j has no call in flight.
        """
        if self._end is not None:
            raise SchedulerError("the run has ended")
        component = self._component(name)
        flight = component.flight
        if flight is None:
            raise SchedulerError(f"{name} has no call in flight")
        if charge < 0 or (
            charge and (not component.decl.routes or flight.batch is None)
        ):
            raise SchedulerError(f"{name}: no network time for this call: {charge}")
        try:
            reported, position = self._check(
                component, flight, result, measured_duration, charge
            )
        except ReturnViolation:
            component.violations += 1
            raise
        if component.measured or not charge:
            return self._commit(
                component, flight, result, reported, position, busy=component.measured
            )
        # A charged call is a measured call whose duration is the charge: one stamp,
        # t_e = t_b + C, at (t_e, 1) (S4 4.5.4, 4.5.6 item 2).
        t_e = reported + charge
        return self._commit(component, flight, result, t_e, Position(t_e, 1), busy=True)

    def _check(
        self,
        component: ComponentState,
        flight: Flight,
        result: Result,
        measured_duration: int | None,
        charge: int,
    ) -> tuple[int, Position]:
        name = component.name

        def violation(kind: ViolationKind, detail: str) -> ReturnViolation:
            return ReturnViolation(name, kind, detail)

        bound = flight.bound
        if component.measured:
            if result.t_end is not None:
                raise violation(
                    ViolationKind.T_END_UNEXPECTED, "a measured result has no t_end"
                )
            if measured_duration is None or measured_duration < 0:
                raise SchedulerError(f"{name}: a measured result needs its duration")
            t_end = flight.start + max(
                measured_duration + charge, component.decl.lookahead
            )
        else:
            if result.t_end is None:
                raise violation(
                    ViolationKind.T_END_MISSING, "a model result needs t_end"
                )
            t_end = result.t_end
        # Check 1: t_b <= t_end <= B.t.
        if t_end < flight.start:
            raise violation(
                ViolationKind.T_END_BEFORE_BATCH, f"t_end {t_end} before {flight.start}"
            )
        if bound is not None and t_end > bound.t_ticks:
            raise violation(
                ViolationKind.T_END_BEYOND_BOUND,
                f"t_end {t_end} after bound {bound.t_ticks}",
            )
        # Check 2: every output is stamped t_end (R3).
        for output in result.outputs:
            if output.stamp is not None and output.stamp != t_end:
                raise violation(
                    ViolationKind.STAMP_NOT_T_END,
                    f"output on {output.port!r} stamped {output.stamp}, t_end {t_end}",
                )
        batch = flight.batch
        if batch is None:
            # Check 5: an eager call emits nothing and does not end.
            if result.outputs:
                raise violation(
                    ViolationKind.EAGER_OUTPUT, "a call without a batch emitted"
                )
            if result.end is not None:
                raise violation(ViolationKind.EAGER_END, "a call without a batch ended")
            position = (
                component.tau if t_end == component.tau.t_ticks else Position(t_end, 0)
            )
        else:
            position = after(batch) if t_end == batch.t_ticks else Position(t_end, 1)
            # Check 3: lb(b) <= output position <= B.
            assert flight.floor is not None
            if result.outputs and position < item_lower_bound(batch, flight.floor):
                ports = ", ".join(
                    repr(port) for port in sorted({o.port for o in result.outputs})
                )
                lookahead = component.decl.lookahead
                remainder = flight.floor - batch.t_ticks
                raise violation(
                    ViolationKind.OUTPUT_BELOW_LOWER_BOUND,
                    f"outputs on ports {ports} at time {t_end} ticks (position {position})"
                    f" are below lower bound {flight.floor} ticks"
                    f" (position {item_lower_bound(batch, flight.floor)}): triggering input"
                    f" effective time {flight.floor - lookahead} ticks + declared lookahead"
                    f" {lookahead} ticks (inherited through timers when applicable);"
                    f" fix: pass after= for at least {remainder} ticks from the current"
                    f" call's batch time {batch.t_ticks} ({remainder}/timebase seconds),"
                    " or declare a smaller lookahead",
                )
            if (
                (result.outputs or result.end is not None)
                and bound is not None
                and t_end != batch.t_ticks
                and t_end >= bound.t_ticks
            ):
                raise violation(
                    ViolationKind.OUTPUT_AT_BOUND_TIME,
                    f"output or end at t_end {t_end} = bound time {bound.t_ticks}",
                )
        # Check 4: no timer before t_end.
        seen: set[str] = set()
        for timer in result.timers:
            if timer.id in seen:
                raise violation(
                    ViolationKind.DUPLICATE_TIMER_ID, f"timer {timer.id!r} set twice"
                )
            seen.add(timer.id)
            if timer.at < flight.start or (timer.at < t_end and not component.measured):
                # A measured component cannot know t_end: a timer between its start
                # and t_end is due at τ after the call, like a busy input (4.8).
                raise violation(
                    ViolationKind.TIMER_BEFORE_T_END,
                    f"timer {timer.id!r} at {timer.at} < {t_end}",
                )
            if batch is None:
                at = Position(timer.at, 0) if timer.at > t_end else position
                if before(at, flight.previous_next):
                    raise violation(
                        ViolationKind.EAGER_TIMER_BEFORE_NEXT_EVENT,
                        f"timer {timer.id!r} at {at} before N {flight.previous_next}",
                    )
        self._check_ports(component, result.outputs)
        return t_end, position

    @staticmethod
    def _request_open(component: ComponentState, request_id: str) -> bool:
        """Whether the sender still has the request open (S3 3.4 item 1).

        A request is open until it is answered and the reply has been handed to the
        sender in a call; a reply still waiting in `pending` or `held` keeps it open.
        """
        return request_id in component.outstanding or any(
            item.reply_to == request_id
            for item in (*component.pending, *component.held)
        )

    def _check_ports(
        self, component: ComponentState, outputs: Sequence[Output]
    ) -> None:
        name = component.name
        requests: set[str] = set()
        replies: set[str] = set()
        for output in outputs:
            kind = component.decl.port_kind(output.port)
            if output.receiver is not None:
                self._check_receiver(name, output, output.receiver, kind)
            if kind is PortKind.REQUEST:
                if output.request_id is None:
                    raise ReturnViolation(
                        name,
                        ViolationKind.REQUEST_WITHOUT_ID,
                        f"request on {output.port!r}",
                    )
                if (
                    self._request_open(component, output.request_id)
                    or output.request_id in requests
                ):
                    raise ReturnViolation(
                        name, ViolationKind.REQUEST_ID_REUSED, repr(output.request_id)
                    )
                requests.add(output.request_id)
                if output.reply_to is not None:
                    raise ReturnViolation(
                        name,
                        ViolationKind.REPLY_FIELDS_ON_MESSAGE_PORT,
                        "reply_to on a request",
                    )
            elif kind is PortKind.REPLY:
                if (
                    output.reply_to is None
                    or output.reply_to not in component.delivered_requests
                    or output.reply_to in replies
                ):
                    raise ReturnViolation(
                        name,
                        ViolationKind.REPLY_UNKNOWN_REQUEST,
                        f"reply_to {output.reply_to!r} names no outstanding request",
                    )
                requester, _ = component.delivered_requests[output.reply_to]
                routes = self._routes.get((name, output.port, requester), ())
                if (
                    len(routes)
                    + sum(
                        1
                        for _ in self._retired_connections(name, output.port, requester)
                    )
                    != 1
                ):
                    raise ReturnViolation(
                        name,
                        ViolationKind.REPLY_UNKNOWN_REQUEST,
                        f"reply port {output.port!r} has no unique route to {requester!r}",
                    )
                replies.add(output.reply_to)
                if output.request_id is not None:
                    raise ReturnViolation(
                        name,
                        ViolationKind.REPLY_FIELDS_ON_MESSAGE_PORT,
                        "request_id on a reply",
                    )
            elif kind is PortKind.DYNAMIC_INSTANCE_REQUEST:
                if _dynamic_instance_request(output.value) is None:
                    raise ReturnViolation(
                        name,
                        ViolationKind.DYNAMIC_INSTANCE_REQUEST_INVALID,
                        f"value on {output.port!r} is not an awere.dynamic-instances request",
                    )
            elif kind is PortKind.DYNAMIC_INSTANCE_REPLY:
                raise ReturnViolation(
                    name,
                    ViolationKind.OUTPUT_ON_FRAMEWORK_PORT,
                    f"output on {output.port!r}",
                )
            elif output.request_id is not None or output.reply_to is not None:
                raise ReturnViolation(
                    name,
                    ViolationKind.REPLY_FIELDS_ON_MESSAGE_PORT,
                    f"request_id or reply_to on message port {output.port!r}",
                )

    def _check_receiver(
        self, name: str, output: Output, receiver: str, kind: PortKind
    ) -> None:
        """S4 4.5.5 check 8, decided by the connection graph alone (S3 3.3 item 5).

        An instance of a connected group passes whether it is minted or not: a
        sender can run ahead of the requester (S3 3.8), so whether the instance exists
        yet is a question of commit order. It is a delivery fact, like fan-out's.
        """
        if kind is not PortKind.MESSAGE:
            raise ReturnViolation(
                name,
                ViolationKind.OUTPUT_RECEIVER_NOT_ALLOWED,
                f"receiver on {kind.value} port {output.port!r}",
            )
        port = output.port
        if (name, port, receiver) in self._routes:
            return
        group = _instance_group(receiver)
        if group not in self._instance_ports.get((name, port), ()):
            raise ReturnViolation(
                name,
                ViolationKind.OUTPUT_RECEIVER_UNKNOWN,
                f"{receiver!r} has no connection from {name}.{port}",
            )

    def _commit(
        self,
        component: ComponentState,
        flight: Flight,
        result: Result,
        t_end: int,
        position: Position,
        *,
        busy: bool,
    ) -> Commit:
        """Commit a checked result; `t_end` is the end of the call, the charged end
        t_e for a charged call, and `busy` whether the call was busy (S4 4.5.6)."""
        name = component.name
        batch = flight.batch
        emitted = bool(result.outputs)
        component.flight = None
        # τ and the position of timers at t_end (S4 4.5.4).
        if batch is None:
            tau = position
            at_t_end = position
            call_floor = flight.floor
        else:
            continuation = emitted or t_end == batch.t_ticks
            tau = position if continuation else Position(t_end, 0)
            at_t_end = tau
            call_floor = flight.floor
        if tau < component.tau:
            raise SchedulerInvariantError(f"{name}: τ would decrease to {tau}")
        if busy and result.end is None and batch is not None:
            # Busy placement (S7 7.8.4 item 6): what the call moves to τ lies in
            # its busy interval, strictly after its batch.
            for item in component.pending:
                if item.effective < tau and not batch < item.effective:
                    raise EarlyInput(
                        f"input {item.id} at {item.effective} is pending at {name},"
                        f" not after the batch {batch} of its busy call"
                    )
        component.tau = tau
        component.last_call = LastCall(batch, busy)
        # The timer table (S4 4.5.4).
        for timer_id in result.cancel:
            if component.timers.pop(timer_id, None) is None:
                self._journal.timer_cancels_unknown.append((name, timer_id))
        for timer in result.timers:
            at = Position(timer.at, 0) if timer.at > t_end else at_t_end
            floor = timer.at if call_floor is None else max(timer.at, call_floor)
            floor = max(floor, at.t_ticks)
            component.timers[timer.id] = TimerItem(timer.id, timer.at, at, floor)
        if busy and result.end is None:
            # Inputs that took effect while the call was busy are delivered at the
            # next call, at τ after the call, with their floors from it; the
            # component's own timers that fell due meanwhile fire there too, and so
            # does a timer the result set for a time in [r, t_e) (S4 4.5.6 item 6,
            # 4.8 item 5).
            self._delay_to_tau(component)
        ended = result.end is not None
        if result.end is not None:
            self._end_component(component, position, result.end)
        else:
            self._apply_wake_on(component, result.wake_on, batch)
            if busy:
                # Held inputs that the result releases take effect at τ at the
                # earliest, by the same rule (4.5.2 item 3.4).
                component.pending.delay_to(tau)
        records: list[OutputRecord] = []
        added: list[InstanceAdded] = []
        if (
            busy
            and emitted
            and (
                component.group is not None
                if self.records_settles
                else self._may_be_removed_before(component, position)
            )
        ):
            # A busy call of a dynamic instance may end past the position at which
            # its manager removes it (S4 4.6.3 item 3): its outputs wait until that
            # is decided (`_decide_releases`, `_apply_releases`).
            self._parking = component.parked
        try:
            for emission, output in enumerate(result.outputs):
                records.append(self._emit(component, position, emission, output, added))
        finally:
            self._parking = None
        if emitted:
            self._last_event = earliest_max(self._last_event, position)
            cap = self._spec.max_microsteps_per_instant
            if cap is not None and position.microstep > cap:
                self._add_pending_end(
                    PendingEnd(
                        Position(position.t_ticks, cap + 1),
                        "max_microsteps_per_instant",
                    )
                )
        self._check_items(component)
        if not self.records_settles:
            self._decide_releases()
        self._evaluate_limits()
        return Commit(
            component=name,
            t_end=t_end,
            position=position,
            tau=tau,
            outputs=tuple(records),
            added=tuple(added),
            ended=ended,
        )

    def _may_be_removed_before(
        self, component: ComponentState, position: Position
    ) -> bool:
        """Whether a remove of the dynamic instance may lie before `position`."""
        if component.group is None:
            return False
        limit = component.removal_at
        if limit is None:
            limit = self._removal_bound(component, self.view())
        return before(limit, position)

    def _removal_bound(self, component: ComponentState, view: GraphView) -> Pos:
        """R_m (S4 4.6.3 item 2), also for an instance that has ended and so has
        left the graph: its manager may still remove it."""
        assert component.group is not None
        managers = self._groups[component.group].managers
        emissions = emission_bounds(view, excluded=(component.name,))
        first = earliest(*(emissions.get(q) for q in managers))
        return None if first is None else after(first)

    @staticmethod
    def _delay_to_tau(component: ComponentState) -> None:
        tau = component.tau
        component.pending.delay_to(tau)
        for timer in component.timers.values():
            if timer.position < tau:
                timer.position = tau
                timer.floor = max(timer.floor, tau.t_ticks)

    def _check_items(self, component: ComponentState) -> None:
        if component.status is not Status.LIVE:
            return
        first = component.next_event()
        if first is not None and first < component.tau:
            raise EarlyInput(
                f"{component.name}: item at {first} before τ {component.tau}"
            )

    def _apply_wake_on(
        self, component: ComponentState, wake_on: WakeOn | None, batch: Position | None
    ) -> None:
        """Set `wake_on` and release or hold inputs (S4 4.5.2 item 3)."""
        if wake_on != component.wake_on and component.held:
            release = after(batch) if batch is not None else component.tau
            still: list[InputItem] = []
            for item in component.held:
                if wake_on is not None and holds(wake_on, item):
                    still.append(item)
                else:
                    item.effective = max(item.effective, release)
                    component.pending.append(item)
            component.held = still
        component.wake_on = wake_on
        if wake_on is not None:
            component.held += component.pending.remove_where(
                lambda item: holds(wake_on, item)
            )

    def _end_component(
        self, component: ComponentState, position: Position, end: End
    ) -> None:
        """`end`: the component ends; a run-ending one makes a pending end."""
        self._journal.ends.append(
            ComponentEndRecord(component.name, position, end.outcome, end.reason)
        )
        if self._latest_end is None or position > self._latest_end:
            self._latest_end = position
        removed = component.removal_at is not None
        component.status = (
            Status.REMOVED if removed and not self.records_settles else Status.ENDED
        )
        component.timers.clear()
        for item in ordered_inputs((*component.pending, *component.held)):
            self._drop(item, "receiver_removed" if removed else "receiver_ended")
        component.pending.clear()
        component.held = []
        if component.decl.run_ending:
            self._add_pending_end(
                PendingEnd(position, "end", component.name, end.outcome, end.reason)
            )

    def _retired_connections(
        self, sender: str, port: str, receiver: str | None
    ) -> Iterable[Connection]:
        for group in self._groups.values():
            for connection in group.connections:
                if (connection.sender, connection.out_port, connection.receiver) != (
                    sender,
                    port,
                    INSTANCE,
                ):
                    continue
                names = (
                    (receiver,)
                    if receiver is not None
                    else (
                        f"{group.id}-{number}"
                        for number in range(1, self._added[group.id] + 1)
                    )
                )
                for name in names:
                    if self._retired_group(name) is group:
                        yield Connection(sender, port, name, connection.in_port)

    def _emit(
        self,
        component: ComponentState,
        position: Position,
        emission: int,
        output: Output,
        added: list[InstanceAdded],
    ) -> OutputRecord:
        name = component.name
        kind = component.decl.port_kind(output.port)
        deliveries: list[str | None] = []
        connections = (
            self._outgoing.get((name, output.port), [])
            if output.receiver is None
            else self._routes.get((name, output.port, output.receiver), [])
        )
        connections = [
            *connections,
            *self._retired_connections(name, output.port, output.receiver),
        ]
        if kind is PortKind.DYNAMIC_INSTANCE_REQUEST:
            deliveries.extend(
                self._handle_dynamic_instance_request(
                    component, position, emission, output, added
                )
            )
        elif kind is PortKind.REPLY:
            assert output.reply_to is not None
            requester, request_id = component.delivered_requests.pop(output.reply_to)
            asker = self._components.get(requester)
            for connection in connections:
                if connection.receiver == requester:
                    deliveries.append(
                        self._deliver(
                            connection.receiver,
                            connection.in_port,
                            sender=name,
                            emission=(0, emission),
                            name=str(emission),
                            origin=position,
                            value=output.value,
                            reply_to=request_id,
                            object_pointers=output.object_pointers,
                        )
                    )
            # A reply that stays parked keeps the request open until it is released
            # (`_decide_releases`, `_apply_releases`), so the outcome does not
            # depend on commit order.
            stays_parked = self._parking is not None and any(
                item.receiver == requester and item.reply_to == request_id
                for item in self._parking
            )
            if asker is not None and not stays_parked:
                asker.outstanding.pop(request_id, None)
        else:
            if kind is PortKind.REQUEST:
                assert output.request_id is not None
                component.outstanding[output.request_id] = position
            for connection in connections:
                deliveries.append(
                    self._deliver(
                        connection.receiver,
                        connection.in_port,
                        sender=name,
                        emission=(0, emission),
                        name=str(emission),
                        origin=position,
                        value=output.value,
                        request_id=output.request_id,
                        object_pointers=output.object_pointers,
                    )
                )
        record = OutputRecord(
            sender=name,
            position=position,
            emission=emission,
            port=output.port,
            value=output.value,
            request_id=output.request_id,
            reply_to=output.reply_to,
            deliveries=tuple(d for d in deliveries if d is not None),
            object_pointers=output.object_pointers,
            receiver=output.receiver,
        )
        self._journal.outputs.append(record)
        key = record.key()
        self._output_index[key] = len(self._journal.outputs) - 1
        heapq.heappush(self._unsettled, key)
        feed = self._feed.get((name, output.port))
        if feed is not None and (
            output.receiver is None
            or (
                output.receiver not in self._components
                and self._retired_group(output.receiver) is None
            )
        ):
            feed.append(
                FeedOutput(
                    name,
                    output.port,
                    position,
                    emission,
                    output.value,
                    output.request_id,
                    output.object_pointers,
                    output.receiver,
                )
            )
        return record

    def _effective_position(self, receiver: str, origin: Position) -> Position:
        target = self._components.get(receiver)
        if target is not None:
            return sample(target.decl.sampled, origin)
        retired = self._retired_group(receiver)
        return origin if retired is None else sample(retired.instance.sampled, origin)

    def _deliver(
        self,
        receiver: str,
        port: str,
        *,
        sender: str,
        emission: tuple[int, int],
        name: str,
        origin: Position,
        value: object,
        reply_to: str | None = None,
        request_id: str | None = None,
        object_pointers: Objects = (),
    ) -> str | None:
        """Make an input pending (or held, or dropped) at its receiver."""
        identifier = input_id(origin, sender, name, receiver, port)
        target = self._components.get(receiver)
        effective = self._effective_position(receiver, origin)
        if (
            target is not None
            and target.added_at is not None
            and origin < target.added_at
        ):
            # The instance did not exist yet at the output's position (S3 3.8). The
            # record depends on commit order (an output committed before the add
            # never meets the instance), so the trajectory leaves it out.
            self._journal.drops.append(
                DropRecord(identifier, receiver, effective, "before_activation")
            )
            return None
        item = InputItem(
            id=identifier,
            receiver=receiver,
            port=port,
            sender=sender,
            emission=emission,
            origin=origin,
            stamp=origin.t_ticks,
            effective=effective,
            value=value,
            reply_to=reply_to,
            request_id=request_id,
            object_pointers=object_pointers,
        )
        if self._parking is not None:
            self._parking.append(item)
            return identifier
        self._place(item)
        return identifier

    def _place(self, item: InputItem) -> None:
        """Make a delivered input pending or held at its receiver, or drop it."""
        receiver = item.receiver
        identifier = item.id
        target = self._components.get(receiver)
        effective = item.effective
        if self._retired_group(receiver) is not None:
            self._drop(item, "receiver_removed")
            return
        if target is not None and (
            target.status is Status.REMOVED
            or (target.status is Status.ENDED and target.removal_at is not None)
        ):
            # A result can remove an ended instance and emit to it before the
            # operation's final settle. The committed removal already wins.
            self._drop(item, "receiver_removed")
            return
        if target is None or target.status is Status.ENDED:
            self._drop(item, "receiver_ended")
            return
        if effective < target.tau and self._busy_moves(target, effective):
            # A busy call made j busy over this time: the input takes effect at τ
            # after that call (S4 4.5.6 item 6, 4.8 item 5), whether it arrived
            # during the call or after its result. j's next call cannot start
            # before it arrives, because the input lies before S_j.
            effective = item.effective = target.tau
        # Soundness (S4 4.6.4): nothing takes effect before τ, or before the bound
        # of a call in flight, which never exceeds the safe time. A journal that
        # places such an input is refused (S7 7.8.4 item 6).
        if effective < target.tau:
            raise EarlyInput(
                f"input {identifier} at {effective} before τ {target.tau} of {receiver},"
                " outside the busy interval of its last call"
            )
        flight = target.flight
        if flight is not None and flight.bound is not None and effective < flight.bound:
            raise EarlyInput(
                f"input {identifier} at {effective} before bound {flight.bound} of {receiver}"
            )
        if target.wake_on is not None and holds(target.wake_on, item):
            target.held.append(item)
        else:
            target.pending.append(item)

    @staticmethod
    def _busy_moves(target: ComponentState, effective: Position) -> bool:
        """Whether the busy rule moves an input at `effective` before τ to τ (S7 7.8.4
        item 6): j's last call was busy and `effective` lies after its batch. When
        the last call is not known (an engine continued from a state), any input of
        an instance that can be busy is moved, as before item 6: its history is in
        an earlier journal."""
        last = target.last_call
        if last is None:
            return target.may_be_busy
        return last.busy and last.batch is not None and last.batch < effective

    def _drop(self, item: InputItem, reason: str) -> None:
        # The position at delivery, not after a busy call moved it (S4 4.8 item 5):
        # whether the input met that call first depends on commit order.
        effective = self._effective_position(item.receiver, item.origin)
        self._journal.drops.append(
            DropRecord(item.id, item.receiver, effective, reason)
        )

    # Dynamic instances -----------------------------------------------------------------

    def _handle_dynamic_instance_request(
        self,
        component: ComponentState,
        position: Position,
        emission: int,
        output: Output,
        added: list[InstanceAdded],
    ) -> list[str | None]:
        """Handle an `awere.dynamic-instances` request (S3 3.8)."""
        parsed = _dynamic_instance_request(output.value)
        assert parsed is not None
        kind, value = parsed
        name = component.name
        activation = after(position)
        instance: str | None = None
        reason: str | None = None
        group_id: str | None = None
        if kind == "add":
            group_id = str(value["group"])
            group = self._groups.get(group_id)
            if group is None:
                reason = "unknown_group"
            elif name not in group.managers:
                reason = "not_authorized"
            elif self._occupancy(group_id) >= group.max_instances:
                reason = "max_instances"
            else:
                instance = self._mint(group_id)
                member_name = str(value.get("name", ""))
                self._add_instance(group, instance, activation)
                added.append(
                    InstanceAdded(
                        instance,
                        group_id,
                        member_name,
                        value.get("config"),
                        position.t_ticks,
                    )
                )
            reply: dict[str, object] = (
                {
                    "kind": "added",
                    "instance": instance,
                    "name": str(value.get("name", "")),
                }
                if instance is not None
                else {"kind": "refused", "request": "add", "reason": reason}
            )
        else:
            target_name = str(value["instance"])
            target = self._components.get(target_name)
            if (
                target is None
                or target.group is None
                or target.status is Status.REMOVED
                or target.removal_at is not None
            ):
                reason = "unknown_instance"
            elif name not in self._groups[target.group].managers:
                reason = "not_authorized"
            else:
                group_id = target.group
                instance = target_name
                # R_m (4.6.3) bounds the instance by the requester's earliest remove.
                if not target.may_be_busy and target.tau > activation:
                    raise SchedulerInvariantError(
                        f"{instance} at τ {target.tau} ran past its removal at {activation}"
                    )
                # An input at or after the removal stays until the instance is gone:
                # its drop names how the instance went, removed or ended, and a call
                # in flight may still end it, whichever commit comes first.
                target.removal_at = activation
            reply = (
                {"kind": "removed", "instance": instance}
                if reason is None
                else {"kind": "refused", "request": "remove", "reason": reason}
            )
        if "reference" in value:
            # S3 3.8 item 3: a reply repeats the request's reference, if it had one.
            reply["reference"] = str(value["reference"])
        self._journal.dynamic_instances.append(
            DynamicInstanceRecord(
                requester=name,
                position=position,
                emission=emission,
                kind=kind,
                group=group_id,
                instance=instance,
                outcome="refused"
                if reason is not None
                else kind + ("ed" if kind == "add" else "d"),
                reason=reason,
            )
        )
        reply_port = component.decl.port_of(PortKind.DYNAMIC_INSTANCE_REPLY)
        if reply_port is None:
            return []
        # The reply is enqueued at commit, from `awere`, at (p.t, p.m + 1).
        return [
            self._deliver(
                name,
                reply_port,
                sender=FRAMEWORK_SENDER,
                emission=(1, emission),
                name=f"dynamic-instance-{emission}",
                origin=activation,
                value=reply,
            )
        ]

    def _occupancy(self, group_id: str) -> int:
        """Dynamic instances of a group that hold a place: added and not removed.

        An instance that ended itself keeps its place until a requester removes it:
        the requester's own commits decide max_instances, which keeps it independent
        of the order of other components' calls.
        """
        return sum(
            1
            for c in self._components.values()
            if c.group == group_id
            and c.status is not Status.REMOVED
            and c.removal_at is None
        )

    def _mint(self, group_id: str) -> str:
        """`<group>-N`, N = 1, 2, 3, ... per group (S3 3.8).

        One requester per group makes the order of a group's adds its
        requester's commit order, which is position order.
        """
        self._added[group_id] += 1
        return f"{group_id}-{self._added[group_id]}"

    def _add_instance(
        self, group: DynamicGroup, instance: str, activation: Position
    ) -> None:
        decl = replace(group.instance, name=instance)
        self._components[instance] = ComponentState(
            decl,
            Status.INITIALIZING,
            activation,
            group=group.id,
            added_at=activation,
            last_call=NO_CALL,
        )
        self._dynamic_instances.append(instance)
        self._connect_instance(group, instance, activation)

    def _connect_instance(
        self, group: DynamicGroup, instance: str, activation: Position | None
    ) -> None:
        """Connect an instance per its group; deliver committed outputs if added now."""
        for connection in group.connections:
            sender = instance if connection.sender == INSTANCE else connection.sender
            receiver = (
                instance if connection.receiver == INSTANCE else connection.receiver
            )
            if sender == receiver:
                continue
            self._connect(
                Connection(sender, connection.out_port, receiver, connection.in_port)
            )
            if receiver == instance and activation is not None:
                self._deliver_committed(
                    sender,
                    connection.out_port,
                    instance,
                    connection.in_port,
                    activation,
                )

    def _deliver_committed(
        self, sender: str, port: str, instance: str, in_port: str, activation: Position
    ) -> None:
        """Deliver to a new instance the outputs already committed at or after its
        activation.

        A sender can run ahead of the requester and commit outputs after the add
        position before the add itself is committed. The instance receives every
        output of its connections at or after its activation, whatever the order
        of commits, so that membership never depends on wall time.
        """
        kind = self._decl(sender).port_kind(port)
        if kind not in (PortKind.MESSAGE, PortKind.REQUEST):
            return
        for output in self._feed.get((sender, port), ()):
            if output.position < activation or output.receiver not in (None, instance):
                continue
            identifier = self._deliver(
                instance,
                in_port,
                sender=sender,
                emission=(0, output.emission),
                name=str(output.emission),
                origin=output.position,
                value=output.value,
                request_id=output.request_id,
                object_pointers=output.object_pointers,
            )
            key = (output.position, sender, output.emission)
            index = self._output_index.get(key)
            if identifier is not None and index is not None:
                record = self._journal.outputs[index]
                self._journal.outputs[index] = replace(
                    record, deliveries=(*record.deliveries, identifier)
                )
            elif identifier is not None:
                # The output's record was handed over by `drain_journal`.
                self._journal.late_deliveries.append((key, identifier))

    def _prune_feed(self) -> None:
        """Forget outputs that no future instance can receive.

        A future add comes from the group's requester at a position no earlier
        than its τ (no input reaches it before τ, and changes are checked against
        τ), so its instance activates after τ_q; earlier outputs never reach a
        instance added later. An ended or removed requester adds nothing more.
        """
        if not self._feed:
            return
        horizon: dict[tuple[str, str], Pos] = {}
        for group in self._groups.values():
            requester = self._components[group.managers[0]]
            start = requester.tau if requester.status is Status.LIVE else None
            for c in group.connections:
                if c.receiver == INSTANCE and c.sender != INSTANCE:
                    key = (c.sender, c.out_port)
                    if key in horizon:
                        horizon[key] = earliest(horizon[key], start)
                    else:
                        horizon[key] = start
        for key, outputs in self._feed.items():
            limit = horizon.get(key)
            self._feed[key] = (
                [] if limit is None else [o for o in outputs if o.position >= limit]
            )

    def initialize_instance(self, instance: str, timers: Iterable[TimerSet]) -> None:
        """Give an added instance's `initialize` result: its initial timers.

        Raises:
            ReturnViolation: for a timer before the add time.
        """
        component = self._component(instance)
        if component.status is not Status.INITIALIZING:
            raise SchedulerError(f"{instance} is not waiting for initialize")
        assert component.added_at is not None
        timers = tuple(timers)
        self._distinct_timers(component, timers)
        for timer in timers:
            self._initial_timer(
                component, timer, component.added_at.t_ticks, component.added_at
            )
        component.status = Status.LIVE
        if not self.records_settles:
            self._decide_removals()

    # Settling dynamic removals and parked releases ---------------------------------

    def decide_settle(self) -> tuple[list[str], list[str]]:
        """Choose the removals and releases that safe time allows now and apply them
        (S4 4.6.3); the live fold records them as a settle event. Returns the removed
        instances and the released input ids, in the order applied: releases first."""
        if self._end is not None:
            return [], []
        released = self._decide_releases()
        removed = self._decide_removals()
        return removed, released

    def apply_settle(self, removed: Sequence[str], released: Sequence[str]) -> None:
        """Apply a recorded settle event without computing safe times (S7B 7B.5).

        A released input is delivered, or dropped after a committed removal of its
        sender, by the recorded removal position alone.

        Raises:
            SchedulerError: if the lists name an id twice, an input that is not
                parked, or an instance that cannot be removed now.
        """
        if self._end is not None:
            if removed or released:
                raise SchedulerError("settle decisions after the run ended")
            return
        self._apply_releases(released)
        self._apply_removals(removed)

    def _decide_releases(self) -> list[str]:
        """Release the parked inputs that no remove can precede, and those after a
        committed removal position (S4 4.6.3 item 3); keep the others."""
        result: list[str] = []
        view: GraphView | None = None
        for component in list(self._components.values()):
            if not component.parked:
                continue
            limit = component.removal_at
            if limit is None:
                if view is None:
                    view = self.view()
                limit = self._removal_bound(component, view)
            keep: list[InputItem] = []
            for item in component.parked:
                if component.removal_at is None and before(limit, item.origin):
                    keep.append(item)
                    continue
                if self._release_parked(component, item):
                    view = None
                result.append(item.id)
            component.parked = keep
        return result

    def _apply_releases(self, released: Sequence[str]) -> list[str]:
        chosen = set(released)
        parked = {i.id for c in self._components.values() for i in c.parked}
        if len(chosen) != len(released) or not chosen <= parked:
            raise SchedulerError("settle released ids are duplicated or not parked")
        result: list[str] = []
        for component in list(self._components.values()):
            if not component.parked:
                continue
            keep: list[InputItem] = []
            for item in component.parked:
                if item.id not in chosen:
                    keep.append(item)
                    continue
                self._release_parked(component, item)
                result.append(item.id)
            component.parked = keep
        return result

    def _release_parked(self, component: ComponentState, item: InputItem) -> bool:
        """Unpark `item` of `component`: drop it as `sender_removed` if it lies after
        the committed removal position, else deliver it. True if it was delivered."""
        removal = component.removal_at
        delivered = removal is None or not before(removal, item.origin)
        if delivered:
            self._place(item)
        else:
            self._drop(item, "sender_removed")
        self._release_reply(item)
        return delivered

    def _release_reply(self, item: InputItem) -> None:
        """Close the request a released parked reply answers."""
        if item.reply_to is not None:
            asker = self._components.get(item.receiver)
            if asker is not None:
                asker.outstanding.pop(item.reply_to, None)

    def _decide_removals(self) -> list[str]:
        """Remove the dynamic instances whose removal position has been reached (S3
        3.8): a live one once it has processed everything before the removal position
        r and no input before r can still reach it, S_m >= r."""
        result: list[str] = []
        view: GraphView | None = None
        for component in list(self._components.values()):
            removal = component.removal_at
            if removal is None or self._removal_blocked(component) is not None:
                continue
            if component.status is Status.LIVE:
                if view is None:
                    view = self.view()
                if before(safe_time(view, component.name).value, removal):
                    continue
            self._retire(component)
            result.append(component.name)
        return result

    def _apply_removals(self, removed: Sequence[str]) -> list[str]:
        chosen = set(removed)
        if len(chosen) != len(removed) or not chosen <= self._components.keys():
            raise SchedulerError("settle removed instances are duplicated or unknown")
        result: list[str] = []
        for component in list(self._components.values()):
            if component.name not in chosen:
                continue
            blocked = self._removal_blocked(component)
            if blocked is not None:
                raise SchedulerError(blocked)
            self._retire(component)
            result.append(component.name)
        return result

    def _removal_blocked(self, component: ComponentState) -> str | None:
        """Why `component` cannot be removed now, whatever safe time says, or None.

        A live instance needs a removal position, no call in flight and nothing
        left before that position. An ended instance can also be retired."""
        removal = component.removal_at
        ended = component.status is Status.ENDED
        if (
            removal is None
            or component.group is None
            or (component.status is not Status.LIVE and not ended)
            or component.flight is not None
        ):
            return f"settle cannot remove {component.name}"
        if not ended:
            next_event = component.next_event()
            if next_event is not None and next_event < removal:
                return f"settle removes {component.name} before its next input or timer"
        return None

    def _retire(self, component: ComponentState) -> None:
        """Remove a dynamic instance: its timers go and its inputs are dropped as
        `receiver_removed`."""
        component.status = Status.REMOVED
        component.timers.clear()
        for item in ordered_inputs((*component.pending, *component.held)):
            self._drop(item, "receiver_removed")
        component.pending.clear()
        component.held = []

    # Framework events and the end ------------------------------------------------

    def _add_pending_end(self, end: PendingEnd) -> None:
        if end.condition == "end" and end.component is not None:
            # X (4.12.2) bounds every sender of a run-ending component by its
            # earliest end, so none of them can have passed the actual end.
            for c in self._connections:
                sender = self._components.get(c.sender)
                if (
                    c.receiver == end.component
                    and sender is not None
                    and sender.name != end.component
                    and not sender.may_be_busy
                    and sender.tau > end.position
                    # An instance added after the end never ran before it.
                    and (sender.added_at is None or sender.added_at <= end.position)
                ):
                    raise SchedulerInvariantError(
                        f"{sender.name} at τ {sender.tau} ran past the end of"
                        f" {end.component} at {end.position}"
                    )
        self._pending_ends.append(end)

    def _limits(self) -> list[tuple[str, str | None, int]]:
        limits: list[tuple[str, str | None, int]] = []
        if self._spec.max_messages is not None:
            limits.append(("*", None, self._spec.max_messages))
        for name, component in sorted(self._components.items()):
            if component.decl.max_messages is not None:
                limits.append((name, name, component.decl.max_messages))
        return limits

    def _evaluate_limits(self, elapsed: Mapping[str, int] | None = None) -> None:
        """`max_messages` and per-component limits, decided below the frontier (4.12.4).

        Committed outputs wait in `_unsettled` until the frontier passes them; then
        they are counted in (position, sender, emission index) order. No output
        can appear below the frontier later, so the counts never depend on the
        order of commits. A limit that was reached has the count -1.
        """
        if not self._unsettled:
            return
        line = self._frontier(elapsed)
        settled: list[tuple[Position, str, int]] = []
        while self._unsettled and before(self._unsettled[0][0], line):
            settled.append(heapq.heappop(self._unsettled))
        if not settled:
            return
        limits = [
            limit
            for limit in self._limits()
            if self._limit_counts.get(limit[0], 0) >= 0
        ]
        for key in settled:
            for name, sender, limit in limits:
                count = self._limit_counts.get(name, 0)
                if count < 0 or (sender is not None and key[1] != sender):
                    continue
                count += 1
                if count >= limit:
                    self._limit_counts[name] = -1
                    condition = (
                        "max_messages" if sender is None else "component_max_messages"
                    )
                    self._add_pending_end(
                        PendingEnd(key[0], condition, component=sender)
                    )
                else:
                    self._limit_counts[name] = count

    def settle(self, elapsed: Mapping[str, int] | None = None) -> None:
        """Decide limits below the frontier and prune the feed.

        This is the part of `step_framework` that processes no event. It is a
        function of the state (and `elapsed`) and idempotent: calling it again
        without another operation in between changes nothing. A persisting driver
        calls it after every operation so that a replay that does the same
        reaches the same state (S7 7.8). Unless `records_settles`, it also decides
        dynamic removals and parked releases (`decide_settle`); a journal fold in
        the settled dialect settles them only at explicit events.
        """
        if self._end is not None:
            return
        self._evaluate_limits(elapsed)
        if not self.records_settles:
            self._decide_releases()
            self._decide_removals()
        self._prune_feed()
        self._forget_removed()

    def _forget_removed(self) -> None:
        removed = {
            name
            for name, c in self._components.items()
            if c.status is Status.REMOVED
            and not c.parked
            and (
                c.decl.max_messages is None
                or not any(key[1] == name for key in self._unsettled)
            )
        }
        if not removed:
            return
        for name in removed:
            del self._components[name]
            self._limit_counts.pop(name, None)
        self._dynamic_instances = [
            name for name in self._dynamic_instances if name not in removed
        ]
        connections = [
            c
            for c in self._connections
            if c.sender not in removed and c.receiver not in removed
        ]
        self._connections = []
        self._outgoing.clear()
        self._routes.clear()
        for connection in connections:
            self._connect(connection)

    @property
    def pending_ends(self) -> tuple[RunEnd, ...]:
        """The pending ends of the run in the order they were added (S4 4.12.3)."""
        return tuple(_run_end(end) for end in self._pending_ends)

    def count_violation(self, name: str) -> None:
        """Count a protocol violation found outside `accept` (S5 5.14, S10 10.7).

        `accept` counts the violations of the S4 return checks itself; a host
        connection counts the others (framing, schema, object_pointers) through this.
        """
        self._component(name).violations += 1

    def step_framework(
        self, elapsed: Mapping[str, int] | None = None
    ) -> FrameworkEvent | None:
        """Process at most one framework event (S4 4.7.1, 4.11.1, 4.12).

        Returns the event, or None when nothing is due. Events other than limit
        decisions wait until no call is in flight and no instance is initializing.
        """
        if self._end is not None:
            return None
        self.settle(elapsed)
        if self.in_flight() or self.initializing():
            return None
        live = [c for c in self._components.values() if c.status is Status.LIVE]
        if not live and self.pending_end() is None:
            self._finish([RunEnd("all_ended", self._latest_end)])
            return FrameworkEvent("all_ended", self._end_position())
        # With nothing live and a pending end, the earliest one ends the run
        # whatever the order in which the calls committed (S4 4.12.3, 4.14).
        next_event = earliest(*(c.next_event() for c in live))
        if (
            next_event is None
            and not self._checkpoints
            and not self._injections
            and not self._pending_ends
        ):
            self._finish([RunEnd("quiescence", self._last_event)])
            return FrameworkEvent("quiescence", self._last_event)
        due = self._framework_position()
        if due is None or before(next_event, due):
            return None
        pending = self.pending_end()
        end_time = self._spec.end_time
        if pending is not None and pending == due:
            ends = sorted(
                (e for e in self._pending_ends if e.position == due),
                key=lambda e: (
                    DRAINING_CONDITIONS.index(e.condition),
                    e.component or "",
                ),
            )
            self._finish([_run_end(e) for e in ends])
            return FrameworkEvent(ends[0].condition, due)
        # At one position: pending end, checkpoint, logical end time, injection.
        if self._checkpoints and Position(self._checkpoints[0], 0) == due:
            self._capture(self._checkpoints.pop(0))
            return FrameworkEvent("checkpoint", due)
        if end_time is not None and Position(end_time, 0) == due:
            self._finish([RunEnd("end_time", due)])
            return FrameworkEvent("end_time", due)
        assert self._injections and self._injections[0][1].position == due
        index = 0
        while self._injections and self._injections[0][1].position == due:
            _, injection = self._injections.pop(0)
            self._deliver(
                injection.instance,
                injection.port,
                sender=FRAMEWORK_SENDER,
                emission=(0, index),
                name=f"injection-{index}",
                origin=due,
                value=injection.value,
            )
            index += 1
        return FrameworkEvent("injection", due)

    def _end_position(self) -> Pos:
        return None if self._end is None else self._end.position

    def _capture(self, time: int) -> None:
        """A scheduled checkpoint: a single-time cut at (T, 0) (S4 4.11.1)."""
        at = Position(time, 0)
        self._journal.cuts.append(CutRecord(time, self._cut(busy_after=at)))

    def _cut(self, busy_after: Position | None = None) -> dict[str, ComponentCut]:
        result: dict[str, ComponentCut] = {}
        for name, c in sorted(self._components.items()):
            busy = None
            if busy_after is not None and c.tau > busy_after:
                busy = c.tau.t_ticks
            result[name] = ComponentCut(
                tau=c.tau,
                status=c.status.value,
                timers=tuple(
                    (t.id, t.at, t.position, t.floor)
                    for t in sorted(c.timers.values(), key=lambda t: t.id)
                ),
                pending=tuple(sorted((i.id, i.effective) for i in c.pending)),
                held=tuple(sorted((i.id, i.effective) for i in c.held)),
                wake_on=wake_text(c.wake_on),
                busy_until=busy,
            )
        return result

    def cut(self) -> dict[str, ComponentCut]:
        """An on-demand mixed-time cut: each component at its own τ (S4 4.11.2)."""
        if self.in_flight():
            raise SchedulerError("a cut is taken when no call is in flight")
        return self._cut()

    def stop(self) -> EndRecord:
        """A user stop (S10): ends the run once no call is in flight."""
        if self._end is None:
            if self.in_flight():
                raise SchedulerError("stop waits for the calls in flight")
            self._finish([RunEnd("user_stop", None)])
        assert self._end is not None
        return self._end

    def fail(self, component: str, kind: str) -> EndRecord:
        """End the run on a failure of `component`, such as a protocol violation."""
        if self._end is None:
            self._finish([RunEnd("failure", None, component, kind)])
        assert self._end is not None
        return self._end

    def _finish(self, ends: list[RunEnd]) -> None:
        position = ends[0].position
        draining = ends[0].condition in DRAINING_CONDITIONS
        ran_past: tuple[str, ...] = ()
        after_end: tuple[tuple[str, Position, int], ...] = ()
        if draining and position is not None:
            ran_past = tuple(
                name for name, c in sorted(self._components.items()) if c.tau > position
            )
            # Outputs after the end are still above the frontier, except where a
            # run-ending component with L > 0 ended below its own start; the
            # journal covers those since this engine was created or restored.
            keys = {k for k in self._unsettled if k[0] > position}
            keys |= {o.key() for o in self._journal.outputs if o.position > position}
            after_end = tuple(sorted((k[1], k[0], k[2]) for k in keys))
        self._end = EndRecord(
            ends=tuple(ends),
            final_tau={name: c.tau for name, c in self._components.items()},
            ran_past=ran_past,
            after_end=after_end,
            held={
                name: tuple(sorted(i.id for i in c.held))
                for name, c in self._components.items()
                if c.held
            },
            unanswered={
                name: tuple(sorted(c.outstanding))
                for name, c in self._components.items()
                if c.outstanding
            },
            pending={
                name: tuple(sorted(i.id for i in c.pending))
                for name, c in self._components.items()
                if c.pending
            },
            violations={
                name: c.violations
                for name, c in self._components.items()
                if c.violations
            },
        )

    def include_after_end(self, keys: Iterable[tuple[str, Position, int]]) -> EndRecord:
        """Include committed outputs preserved by the driver outside the scheduler."""
        assert self._end is not None
        after_end = tuple(sorted(set(self._end.after_end).union(keys)))
        if after_end != self._end.after_end:
            self._end = replace(self._end, after_end=after_end)
        return self._end

    # Framework state -------------------------------------------------------------

    def state(self, *, include_flights: bool = False) -> dict[str, object]:
        """The complete framework state as a portable value (S7 framework state).

        It holds everything the engine needs to continue from this cut: every
        component's τ, timer table, pending and held inputs, `wake_on`, request
        bookkeeping, dynamic-instance fields and violation counts; retained dynamic
        instances in add order and the per-group mint counters; the remaining
        checkpoints and planned injections; pending ends; message-limit counts and
        the outputs not yet below the frontier; the committed outputs an instance
        added later may still receive; the last event position. The journal is not
        state. `Scheduler.from_state(spec, state)` continues the run. The document
        is written by `schedule.state.encode_state`, as framework state.

        Args:
            include_flights: also describe calls in flight (for comparisons; a
                state with calls in flight cannot be restored).

        Raises:
            SchedulerError: if a call is in flight and `include_flights` is false.
        """
        if self.in_flight() and not include_flights:
            raise SchedulerError(
                "the framework state is taken when no call is in flight"
            )
        self._prune_feed()
        return encode_state(
            FrameworkState(
                components=self._components,
                dynamic_instances=self._dynamic_instances,
                added=self._added,
                checkpoints=self._checkpoints,
                injections=self._injections,
                changes=self._changes,
                pending_ends=self._pending_ends,
                limit_counts=self._limit_counts,
                unsettled=self._unsettled,
                feed=self._feed,
                last_event=self._last_event,
                latest_end=self._latest_end,
                recording_positions=self._recording_positions,
            ),
            include_flights=include_flights,
        )

    @classmethod
    def from_state(
        cls, spec: ScheduleSpec, state: object, *, journal_fold: bool = False
    ) -> Scheduler:
        """A scheduler that continues from `state()` taken under the same `spec`, in
        `schedule.state.decode_state`.

        Raises:
            SchedulerError: for another state format or a state with calls in flight.
        """
        data = state_document(state)
        try:
            engine = cls(spec, journal_fold=journal_fold)
            engine._continue_from(decode_state(spec, data))
        except SchedulerError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
            # A malformed document is refused, not an internal error (and not an
            # `assert`, which `python -O` removes).
            raise SchedulerError(
                f"the scheduler state is malformed: {type(error).__name__}: {error}"
            ) from None
        return engine

    def _continue_from(self, state: FrameworkState) -> None:
        """Take the decoded `state` in place of the fresh one of the constructor."""
        self._recording_positions = dict(state.recording_positions)
        self._components = dict(state.components)
        self._dynamic_instances = list(state.dynamic_instances)
        for instance in self._dynamic_instances:
            group = self._groups[cast(str, self._components[instance].group)]
            self._connect_instance(group, instance, None)
        self._added = dict(state.added)
        self._checkpoints = list(state.checkpoints)
        self._injections = list(state.injections)
        self._changes = state.changes
        self._pending_ends = list(state.pending_ends)
        self._limit_counts = dict(state.limit_counts)
        self._unsettled = list(state.unsettled)
        for key, outputs in state.feed.items():
            self._feed.setdefault(key, []).extend(outputs)
        self._last_event = state.last_event
        self._latest_end = state.latest_end

    def inject(
        self,
        target: str,
        port: str,
        position: Position,
        value: object,
        *,
        check: bool = True,
    ) -> ChangeCheck:
        """Apply an injection from `awere` to the current cut (S4 4.11.3, S10 10.9).

        The change is checked first. A refused change is not applied unless
        `check` is false, which forces it (for tests: the engine's soundness
        assertions then fire when the refusal was right).

        Raises:
            SchedulerError: if a call is in flight.
        """
        outcome = check_change(self.cut_state(), target, position)
        if check and not outcome.admissible:
            return outcome
        number = self._changes
        self._changes += 1
        self._deliver(
            target,
            port,
            sender=FRAMEWORK_SENDER,
            emission=(2, number),
            name=f"change-{number}",
            origin=position,
            value=value,
        )
        self._last_event = earliest_max(self._last_event, position)
        return outcome

    def replace_pending(
        self,
        input_id: str,
        *,
        position: Position | None = None,
        value: object = None,
        replace_value: bool = False,
        check: bool = True,
    ) -> ChangeCheck:
        """Give a pending or held input a new position or value (S4 4.11.3).

        The change is checked as an item of the receiver at the new position
        (the old one when only the value changes). A moved input takes its new
        position as its origin and effective position, after sampling (4.9);
        it keeps its id. A refused change is not applied unless `check` is false.

        Raises:
            SchedulerError: if a call is in flight or no input has the id.
        """
        found = self.pending_input(input_id)
        if found is None:
            raise SchedulerError(f"no pending or held input {input_id!r}")
        receiver, _, current = found
        target = position if position is not None else current
        outcome = check_change(self.cut_state(), receiver, target)
        if check and not outcome.admissible:
            return outcome
        component = self._component(receiver)
        for item in (*component.pending, *component.held):
            if item.id != input_id:
                continue
            if position is not None:
                item.origin = position
                effective = sample(component.decl.sampled, position)
                if item in component.pending:
                    component.pending.move(item, effective)
                else:
                    item.effective = effective
                self._last_event = earliest_max(self._last_event, position)
            if replace_value:
                # A replacement value comes from a change set: plain JSON.
                item.value = value
                item.object_pointers = ()
        return outcome

    # Views -----------------------------------------------------------------------

    @property
    def journal(self) -> Journal:
        """Records in commit order (since the last `drain_journal`)."""
        return self._journal

    def drain_journal(self) -> Journal:
        """Hand over the records so far and continue with an empty journal.

        A long run keeps its records in its own journal (the run's store), so
        the engine's memory does not grow with the run. Outputs handed over
        that a dynamic instance receives later are listed in the new
        journal's `late_deliveries`.
        """
        drained, self._journal = self._journal, Journal()
        self._output_index.clear()
        return drained

    def trajectory(self) -> Trajectory:
        """The position-ordered trajectory, cut at a draining end (S4 4.12.3)."""
        return Trajectory.of(self._journal, self._end)

    def cut_state(self) -> CutState:
        """The current state as the change check of S4 4.11.3 sees it."""
        if self.in_flight():
            raise SchedulerError("a cut is taken when no call is in flight")
        used: dict[int, int] = {}

        def use(position: Position) -> None:
            time = position.t_ticks
            used[time] = max(used.get(time, 0), position.microstep)

        for c in self._components.values():
            use(c.tau)
            for timer in c.timers.values():
                use(timer.position)
            for item in (*c.pending, *c.held):
                use(item.effective)
                use(item.origin)
        for key in self._unsettled:
            use(key[0])
        for end in self._pending_ends:
            use(end.position)
        return CutState(
            view=self.view(),
            tau={name: c.tau for name, c in self._components.items()},
            used=used,
        )

    def queued_inputs(self, instance: str) -> tuple[str, ...]:
        """The ids of the pending and held inputs of `instance`, which its removal
        drops; none for an instance the state does not hold."""
        component = self._components.get(instance)
        if component is None:
            return ()
        return tuple(item.id for item in (*component.pending, *component.held))

    def pending_input(self, input_id: str) -> tuple[str, str, Position] | None:
        """The receiver, port and effective position of a pending or held input."""
        for name, c in self._components.items():
            for item in (*c.pending, *c.held):
                if item.id == input_id:
                    return name, item.port, item.effective
        return None


def earliest_max(a: Pos, b: Position) -> Position:
    """The later of a (None meaning nothing yet) and b."""
    return b if a is None or a < b else a
