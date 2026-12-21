"""Differential tests of the incremental safe-time computations (S4 4.6).

- `SharedSearch` computes the path term P of every node in one search and
  the run-end term X from one search per run-ending component; the
  references are the definitions, one search per node (P) or per pair (X).
  X counts the paths into r that do not start at j (23 October); the safe
  time, the bounds and the callable components equal those of the former X,
  which excluded every path containing j.
- The removal term R of every dynamic instance comes from one search of
  emission bounds; the reference is one search of the graph without the
  instance.
- A component's pending inputs (`PendingInputs`) are indexed by effective
  position; the references are the scans of a plain list that the engine did
  before: O_i over every pending input, N_j, and the bound B.

Both must give identical positions on seeded random graphs and operation
sequences, and on every view of random run histories of the scheduler's
property scenarios (random dispatch orders, bounds, eager calls, restores).
"""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping

import pytest

from awere.logical_time.position import Position, after
from awere.schedule.engine import Scheduler
from awere.schedule.policy import Threshold
from awere.schedule.safetime import (
    GraphView,
    NodeView,
    Pos,
    VirtualInstance,
    arrival_at,
    call_bound,
    earliest,
    emission_bounds,
    frontier,
    path_terms,
    removal_term,
    safe_time,
    shared_terms,
    start_position,
)
from awere.schedule.state import ComponentState, InputItem, PendingInputs, Status
from tests.unit.test_sched_properties import FAMILIES, _run

GRAPHS = 3000
HISTORIES = 40


def path_term(view: GraphView, j: str) -> Pos:
    """The reference: the minimum over all paths into j of their arrival
    position (4.6.1), searched in the graph without j (the computation before
    `path_terms`)."""
    return arrival_at(view, j, emission_bounds(view, excluded=(j,)))


def _run_end(view: GraphView, j: str, paths: Callable[[str], Pos]) -> Pos:
    """X_j with `paths(r)` the arrival term of each run-ending r that j sends to."""
    result: Pos = None
    for r in sorted(view.edges.get(j, ())):
        node = view.nodes.get(r)
        if node is None or not node.run_ending or r == j:
            continue
        activation = earliest(node.next_event, node.in_flight_batch, paths(r))
        if activation is not None:
            result = earliest(result, after(activation))
    return result


def reference_run_end_term(view: GraphView, j: str) -> Pos:
    """X_j by its definition (4.12.2): for each run-ending r that j sends to,
    one search of the paths into r that do not start at j."""

    def paths(r: str) -> Pos:
        sources = {
            name: node.start
            for name, node in view.nodes.items()
            if name not in (j, r) and node.start is not None
        }
        return arrival_at(
            view, r, emission_bounds(view, excluded=(r,), sources=sources)
        )

    return _run_end(view, j, paths)


def former_run_end_term(view: GraphView, j: str) -> Pos:
    """X_j before 23 October: the paths into r that do not contain j."""
    return _run_end(
        view, j, lambda r: arrival_at(view, r, emission_bounds(view, excluded=(j, r)))
    )


def former_safe_time(view: GraphView, j: str) -> Pos:
    """S_j with the former X_j; the new X never changes it."""
    return earliest(
        path_term(view, j),
        view.framework,
        former_run_end_term(view, j),
        removal_term(view, j),
        view.nodes[j].cap,
    )


def reference_start(component: ComponentState, elapsed: Mapping[str, int]) -> Pos:
    """O_i with the lower bound of every pending input (before the index)."""
    if component.status is Status.INITIALIZING:
        assert component.added_at is not None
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
    start = start_position(
        [(t.position, t.floor) for t in component.timers.values()]
        + [(i.effective, component.floor_of(i)) for i in component.pending],
        batch=batch,
        measured_batch=measured_batch,
        elapsed=max(elapsed.get(component.name, 0), 0),
        lookahead=component.decl.lookahead,
    )
    # A parked output (S4 4.6.3 item 3) is an emission at its own position.
    return earliest(start, *(i.origin for i in component.parked))


def reference_next_event(component: ComponentState) -> Pos:
    return earliest(
        *(t.position for t in component.timers.values()),
        *(i.effective for i in component.pending),
    )


def reference_bound(scheduler: Scheduler, component: ComponentState, safe: Pos) -> Pos:
    """B over every pending input (before the index)."""
    next_event = reference_next_event(component)
    assert next_event is not None
    items = [t.position for t in component.timers.values()]
    items += [i.effective for i in component.pending]
    holding = scheduler._holds_after_batch(component, next_event)
    if component.held and not holding:
        items += [i.effective for i in component.held if i.effective > next_event]
    return call_bound(safe, next_event, items, holding=holding)


def _position(rng: random.Random) -> Pos:
    if rng.random() < 0.2:
        return None
    return Position(rng.randrange(12), rng.choice([0, 0, 0, 1, 2, 5]))


def random_view(seed: int) -> GraphView:
    """A random live graph: lookaheads, sampling, absent starts, self-loops,
    edges to names that are not live, virtual members, and run-ending nodes
    (none, one or several) with next events and batches in flight."""
    rng = random.Random(seed)
    names = [f"n{k}" for k in range(rng.randrange(1, 10))]
    ending = rng.choice([0.0, 0.2, 0.5])
    nodes = {
        name: NodeView(
            name=name,
            lookahead=rng.choice([0, 0, 0, 1, 2, 7]),
            sampled=rng.choice([None, None, None, 2, 3, 5]),
            start=_position(rng),
            next_event=_position(rng),
            in_flight_batch=_position(rng) if rng.random() < 0.2 else None,
            run_ending=rng.random() < ending,
        )
        for name in names
    }
    density = rng.random()
    targets = [*names, "gone"]
    edges = {
        sender: frozenset(r for r in targets if rng.random() < density)
        for sender in [*names, "gone"]
        if rng.random() < 0.9
    }
    virtual = tuple(
        VirtualInstance(
            f"~t{k}:{requester}",
            requester,
            frozenset(r for r in targets if rng.random() < density),
        )
        for k in range(rng.choice([0, 0, 1, 2]))
        for requester in [rng.choice([*names, "gone"])]
    )
    removers = {
        name: (rng.choice([*names, "gone"]),) for name in names if rng.random() < 0.15
    }
    return GraphView(
        nodes=nodes,
        edges=edges,
        virtual=virtual,
        framework=_position(rng) if rng.random() < 0.3 else None,
        removers=removers,
    )


@pytest.mark.parametrize("chunk", range(3))
def test_run_end_terms_equal_one_search_per_pair_on_random_graphs(chunk: int) -> None:
    """X equals its definition, and the safe time equals the one of the
    former X (paths into r that do not contain j) on every node."""
    compared = finite = changed = 0
    for seed in range(chunk * GRAPHS, (chunk + 1) * GRAPHS):
        view = random_view(seed)
        paths, run_end = shared_terms(view)
        for name in view.nodes:
            expected = reference_run_end_term(view, name)
            assert run_end[name] == expected, (seed, name, run_end[name], expected)
            assert paths[name] == path_term(view, name), (seed, name)
            assert safe_time(view, name).value == former_safe_time(view, name), (
                seed,
                name,
            )
            compared += 1
            finite += expected is not None
            changed += expected != former_run_end_term(view, name)
    assert finite > compared // 5 and finite < compared, (finite, compared)
    # The definitions differ often enough for the safe-time check to matter.
    assert changed > 50, changed


@pytest.mark.parametrize("chunk", range(3))
def test_path_terms_equal_one_search_per_node_on_random_graphs(chunk: int) -> None:
    compared = finite = 0
    for seed in range(chunk * GRAPHS, (chunk + 1) * GRAPHS):
        view = random_view(seed)
        terms = path_terms(view)
        assert set(terms) == set(view.nodes), seed
        for name in view.nodes:
            expected = path_term(view, name)
            assert terms[name] == expected, (seed, name, terms[name], expected)
            compared += 1
            finite += expected is not None
    # Both finite and infinite terms are exercised.
    assert finite > compared // 4 and finite < compared, (finite, compared)


@pytest.mark.parametrize("chunk", range(3))
def test_removal_terms_equal_one_search_per_instance_on_random_graphs(
    chunk: int,
) -> None:
    """R of every instance from the shared search equals its definition, one search of
    the graph without the instance (`removal_term`)."""
    compared = finite = 0
    for seed in range(chunk * GRAPHS, (chunk + 1) * GRAPHS):
        view = random_view(seed)
        removers = dict(view.removers)
        # An instance on the path of its manager's bound, and one that requests itself.
        for name in view.nodes:
            removers.setdefault(name, (sorted(view.nodes)[seed % len(view.nodes)],))
        view = GraphView(view.nodes, view.edges, view.virtual, view.framework, removers)
        for name in view.nodes:
            expected = removal_term(view, name)
            assert safe_time(view, name).removal == expected, (seed, name)
            compared += 1
            finite += expected is not None
    assert finite > compared // 4 and finite < compared, (finite, compared)


def _dynamic_group_view(instances: int) -> GraphView:
    """A World `w` that requested `instances` dynamic instances, each asking `w` and answered by
    it, the shape of a request-reply dynamic group."""
    names = [f"m{k}" for k in range(instances)]
    nodes = {
        name: NodeView(name, lookahead=1, start=Position(10 + k % 7, 0))
        for k, name in enumerate(names)
    }
    nodes["w"] = NodeView("w", lookahead=1, start=Position(12, 0), run_ending=True)
    edges = {name: frozenset({"w"}) for name in names}
    edges["w"] = frozenset(names)
    virtual = VirtualInstance("~agents:w", "w", frozenset({"w"}))
    removers = {name: ("w",) for name in names}
    return GraphView(nodes, edges, (virtual,), None, removers)


def test_the_safe_times_of_a_dynamic_group_take_a_bounded_number_of_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The safe times of every node of one view follow each edge a few times, not once
    per instance: with 200 dynamic instances a dispatch round otherwise ran 200 searches of 200
    nodes for every view (the dynamic-instance run of 2 November)."""
    from awere.schedule import safetime

    view = _dynamic_group_view(200)
    expected = {name: removal_term(view, name) for name in view.nodes}
    edges = sum(len(receivers) for receivers in view.edges.values())
    followed = 0
    original = safetime.reaction

    def counted(node: NodeView, arrived: Position) -> Position:
        nonlocal followed
        followed += 1
        return original(node, arrived)

    monkeypatch.setattr(safetime, "reaction", counted)
    for name in view.nodes:
        assert safe_time(view, name).removal == expected[name], name
    assert followed <= 10 * edges, (followed, edges)


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_incremental_terms_equal_the_scans_in_run_histories(
    family: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every view the engine builds in random runs gives the same path terms,
    starts, next events, bounds and frontier both ways."""
    views = bounds = 0
    original = Scheduler.view
    inside = False

    def checked(self: Scheduler, elapsed: Mapping[str, int] | None = None) -> GraphView:
        nonlocal views, bounds, inside
        view = original(self, elapsed)
        if inside:
            return view
        inside = True
        assert self._frontier(elapsed) == frontier(view)
        terms = path_terms(view)
        for name, node in view.nodes.items():
            expected = path_term(view, name)
            assert terms[name] == expected, (family, name)
            assert safe_time(view, name).paths == expected, (family, name)
            assert safe_time(view, name).run_end == reference_run_end_term(
                view, name
            ), (family, name)
            assert safe_time(view, name).value == former_safe_time(view, name), (
                family,
                name,
            )
            component = self._component(name)
            assert node.start == reference_start(component, elapsed or {}), name
            live = component.status is Status.LIVE
            next_event = reference_next_event(component) if live else None
            assert node.next_event == next_event, name
            if live and next_event is not None and component.flight is None:
                safe = former_safe_time(view, name)
                expected_bound = reference_bound(self, component, safe)
                assert self.bound_limit(name, elapsed) == expected_bound, name
                bounds += 1
        inside = False
        views += 1
        return view

    monkeypatch.setattr(Scheduler, "view", checked)
    for seed in range(HISTORIES):
        scenario = FAMILIES[family](seed)
        eager = Threshold(seed % 3) if seed % 2 else None
        _run(scenario, 7000 + seed, bounds="random", eager=eager, restore=0.1)
    assert views > 100 * HISTORIES and bounds > 100 * HISTORIES, (views, bounds)


def _item(number: int, position: Position) -> InputItem:
    return InputItem(
        id=f"i{number}",
        receiver="r",
        port="in",
        sender="s",
        emission=(0, number),
        origin=position,
        stamp=0,
        effective=position,
        value=number,
    )


@pytest.mark.parametrize("seed", range(20))
def test_pending_inputs_behave_as_a_list(seed: int) -> None:
    """Random appends, takes, removals, moves and delays: the index answers
    what scans of a plain list in arrival order answer."""
    rng = random.Random(seed)
    pending = PendingInputs()
    model: list[InputItem] = []
    made = 0

    def position() -> Position:
        return Position(rng.randrange(8), rng.randrange(3))

    for _ in range(600):
        operation = rng.randrange(10)
        if operation < 4:
            item = _item(made, position())
            made += 1
            pending.append(item)
            model.append(item)
        elif operation == 4 and model:
            at = rng.choice([i.effective for i in model])
            assert pending.take(at) == [i for i in model if i.effective == at]
            model = [i for i in model if i.effective != at]
        elif operation == 5:
            line = position()
            removed = pending.remove_where(lambda i: i.effective >= line)
            assert removed == [i for i in model if i.effective >= line]
            model = [i for i in model if i.effective < line]
        elif operation == 6 and model:
            item = rng.choice(model)
            pending.move(item, position())
        elif operation == 7:
            line = position()
            pending.delay_to(line)
            for item in model:
                if item.effective < line:
                    item.effective = line
        elif operation == 8 and rng.random() < 0.05:
            pending.clear()
            model = []
        assert list(pending) == model and len(pending) == len(model)
        assert all(item in pending for item in model)
        positions = [i.effective for i in model]
        assert pending.earliest() == earliest(*positions)
        probe = rng.choice(positions) if positions else position()
        assert pending.earliest_except(probe) == earliest(
            *(p for p in positions if p != probe)
        )
        assert pending.at(probe) == [i for i in model if i.effective == probe]
