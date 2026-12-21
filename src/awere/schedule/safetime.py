"""Safe time over positions: starts, paths, X, R and F (spec S4 4.6, 4.12.2).

Everything here is a pure function of a `GraphView`. The engine builds the view
from its state; vectors build it from JSON. `None` is the infinite position.

The path minimum is a shortest-path computation in which every edge applies the
receiver's effective-position function e_k and then its lower bound lb_k. Both
are monotone and never decrease a position, so Dijkstra's algorithm is exact.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from awere.logical_time.position import Position, after, lower_bound, out

type Pos = Position | None
"""A position or infinity (None)."""


def earliest(*positions: Pos) -> Pos:
    """The minimum of positions, where None is infinity."""
    finite = [position for position in positions if position is not None]
    return min(finite) if finite else None


def before(a: Pos, b: Pos) -> bool:
    """a < b, where None is infinity."""
    if a is None:
        return False
    return b is None or a < b


def item_lower_bound(position: Position, floor: int) -> Position:
    """lb of an item (S4 4.4.1); a floor below the item's time counts as its time."""
    return lower_bound(position, max(floor, position.t_ticks))


def sample(period: int | None, position: Position) -> Position:
    """e_k(q) of S4 4.6.1 for a receiver with sampling period `period` (or None)."""
    if period is None or position.t_ticks % period == 0:
        return position
    return Position((position.t_ticks // period + 1) * period, 0)


def bump(position: Position, microsteps: int) -> Position:
    """(t, m + microsteps)."""
    return Position(position.t_ticks, position.microstep + microsteps)


def start_position(
    items: Iterable[tuple[Position, int]],
    *,
    batch: tuple[Position, int] | None = None,
    measured_batch: Position | None = None,
    elapsed: int = 0,
    lookahead: int = 0,
) -> Pos:
    """O_i (S4 4.6.1, 4.6.2) from i's non-held items as (position, floor) pairs.

    `batch` is the (position, floor) of a call with a declared duration in flight. A
    measured call contributes the later of the position after its batch and
    (s + max(w, L), 0), with w = `elapsed` rounded down to the tick grid.
    """
    result = earliest(*(item_lower_bound(position, floor) for position, floor in items))
    if batch is not None:
        result = earliest(result, item_lower_bound(*batch))
    if measured_batch is not None:
        progress = Position(measured_batch.t_ticks + max(elapsed, lookahead), 0)
        result = earliest(result, max(after(measured_batch), progress))
    return result


def call_bound(
    safe: Pos,
    batch: Position,
    items: Iterable[Position],
    *,
    holding: bool,
    routes: bool = False,
) -> Pos:
    """B = min(S_j, j's next item after the batch) (S4 4.5.3).

    Held inputs count at (t_b, m_b + 1) while they stay held (4.5.2 item 3). A
    declared-duration instance with routes has the tightest bound, (t_b, m_b + 1),
    whatever S_j is (4.5.3 item 2, 4.5.6 item 1).
    """
    if routes:
        return after(batch)
    later = earliest(*(position for position in items if position != batch))
    return earliest(safe, later, after(batch) if holding else None)


@dataclass(frozen=True, slots=True)
class NodeView:
    """One live component as safe time sees it.

    `start` is O_i (4.6.1), `next_event` is N_i, `in_flight_batch` the position of
    the batch of a call in flight (used by X, 4.12.2), and `cap` a framework cap
    on this component's safe time, such as a pending removal (S3 3.8).
    """

    name: str
    lookahead: int = 0
    sampled: int | None = None
    start: Pos = None
    next_event: Pos = None
    in_flight_batch: Pos = None
    run_ending: bool = False
    cap: Pos = None


@dataclass(frozen=True, slots=True)
class VirtualInstance:
    """A virtual dynamic instance of a group for one manager (4.6.3)."""

    name: str
    manager: str
    receivers: frozenset[str]


@dataclass(frozen=True, slots=True)
class GraphView:
    """The live connection graph with its starts and framework events.

    `edges` maps a sender to its receivers. `framework` is F (4.6.1).
    `removers` maps each live dynamic instance to the managers of
    its group (the R term of 4.6.3).
    """

    nodes: Mapping[str, NodeView]
    edges: Mapping[str, frozenset[str]]
    virtual: tuple[VirtualInstance, ...] = ()
    framework: Pos = None
    removers: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    search: list[SharedSearch] = field(
        default_factory=list, init=False, repr=False, compare=False
    )
    """The view's `SharedSearch`, made on first use."""

    def senders_of(self, receiver: str) -> list[str]:
        return sorted(
            sender
            for sender, receivers in self.edges.items()
            if receiver in receivers and sender in self.nodes
        )


def arrival(node: NodeView, emitted: Position) -> Position:
    """Where an output emitted at `emitted` takes effect at `node`: e_k."""
    return sample(node.sampled, emitted)


def reaction(node: NodeView, arrived: Position) -> Position:
    """The earliest emission of `node` after an input at `arrived`: lb_k (4.6.1)."""
    return out(arrived, node.lookahead)


def emission_bounds(
    view: GraphView,
    excluded: Iterable[str] = (),
    sources: Mapping[str, Position] | None = None,
) -> dict[str, Position]:
    """The earliest emission position of every reachable node.

    By default every live node starts at its own O_i; with `sources`, only the
    given nodes start, at the given positions (used by the change check of
    4.11.3). Nodes in `excluded` are removed from the graph. Virtual instances are
    included under their own names.
    """
    return _emission_search(view, excluded, sources)[0]


def _emission_search(
    view: GraphView,
    excluded: Iterable[str] = (),
    sources: Mapping[str, Position] | None = None,
) -> tuple[dict[str, Position], dict[str, str]]:
    """`emission_bounds` with its shortest-path tree: the node each reached node's
    bound came from (absent for the nodes whose bound is their own start)."""
    removed = set(excluded)
    best: dict[str, Position] = {}
    parent: dict[str, str] = {}
    heap: list[tuple[Position, str]] = []
    starts: Mapping[str, Pos]
    if sources is None:
        starts = {name: node.start for name, node in view.nodes.items()}
    else:
        starts = sources
    for name, start in starts.items():
        if start is None or name in removed:
            continue
        if name not in best or start < best[name]:
            best[name] = start
            heapq.heappush(heap, (start, name))
    virtual_by_requester: dict[str, list[VirtualInstance]] = {}
    for virtual in view.virtual:
        virtual_by_requester.setdefault(virtual.manager, []).append(virtual)
    virtual_names = {virtual.name: virtual for virtual in view.virtual}
    while heap:
        position, name = heapq.heappop(heap)
        if best.get(name) != position:
            continue
        targets: list[tuple[str, Position]] = []
        if name in virtual_names:
            for receiver in sorted(virtual_names[name].receivers):
                node = view.nodes.get(receiver)
                if node is not None and receiver not in removed:
                    targets.append((receiver, reaction(node, arrival(node, position))))
        else:
            for receiver in sorted(view.edges.get(name, ())):
                node = view.nodes.get(receiver)
                if node is not None and receiver not in removed:
                    targets.append((receiver, reaction(node, arrival(node, position))))
            for virtual in virtual_by_requester.get(name, ()):
                if virtual.name not in removed:
                    # The add output at p activates the virtual instance at (p.t, p.m + 1);
                    # its initial timers there have floor p.t, so it can emit at
                    # (p.t, p.m + 2) (4.6.3 item 1).
                    targets.append((virtual.name, bump(position, 2)))
        for target, candidate in targets:
            if target not in best or candidate < best[target]:
                best[target] = candidate
                parent[target] = name
                heapq.heappush(heap, (candidate, target))
    return best, parent


def arrival_at(
    view: GraphView, receiver: str, emissions: Mapping[str, Position]
) -> Pos:
    """The earliest arrival at `receiver` from the given emission bounds."""
    node = view.nodes[receiver]
    result: Pos = None
    for sender in view.senders_of(receiver):
        if sender != receiver and sender in emissions:
            result = earliest(result, arrival(node, emissions[sender]))
    for virtual in view.virtual:
        if receiver in virtual.receivers and virtual.name in emissions:
            result = earliest(result, arrival(node, emissions[virtual.name]))
    return result


_END = "\x00end:"
"""The prefix of the end node of a run-ending component in `SharedSearch`."""


def path_terms(view: GraphView) -> dict[str, Pos]:
    """The path term of every live node (`SharedSearch`)."""
    return SharedSearch(view).paths


def shared_terms(view: GraphView) -> tuple[dict[str, Pos], dict[str, Pos]]:
    """The path term P and the run-end term X of every live node."""
    search = SharedSearch(view)
    return search.paths, {j: search.run_end(j) for j in view.nodes}


class SharedSearch:
    """The path terms P (4.6.1) and run-end terms X (4.12.2) of a view from
    shared shortest-path computations.

    By definition P_j is `arrival_at(view, j, emission_bounds(view,
    excluded=(j,)))`, a search of the graph without j. The same minimum follows
    from the graph with j when every walk counts that does not start at j: a
    walk that passes through j before it ends there arrives no earlier than its
    prefix up to its first arrival at j, because every edge function never
    decreases a position. So one search keeps, for each node, its two earliest
    emission tags with distinct origins (the nodes whose starts the walks
    leave from); P_j takes, for each sender, the earliest role whose origin is
    not j.

    X_j takes, for each run-ending r that j sends to, the activation of r:
    min(N_r, its batch in flight, the earliest arrival at r over the paths into
    r that do not start at j). One search of the graph without r serves every
    j: an end node collects the arrivals at r and starts at min(N_r, batch),
    and its earliest role whose origin is not j is the activation.

    The removal terms R (4.6.3) of all dynamic instances come from one search of emission
    bounds (`removal`).
    `tests/unit/test_sched_safetime_paths.py` compares the three terms with
    searches by their definitions.
    """

    def __init__(self, view: GraphView) -> None:
        self.view = view
        nodes = view.nodes
        successors: dict[str, list[str]] = {}
        for name in nodes:
            successors[name] = [r for r in view.edges.get(name, ()) if r in nodes]
        for virtual in view.virtual:
            successors[virtual.name] = [r for r in virtual.receivers if r in nodes]
        self.successors = successors
        self.requested: dict[str, list[str]] = {}
        for virtual in view.virtual:
            self.requested.setdefault(virtual.manager, []).append(virtual.name)
        self.ending = sorted(r for r, node in nodes.items() if node.run_ending)
        tags = self._search(None)
        senders: dict[str, list[str]] = {name: [] for name in nodes}
        for sender, followers in successors.items():
            for receiver in followers:
                if receiver != sender:
                    senders[receiver].append(sender)
        self.paths: dict[str, Pos] = {}
        for j, node in nodes.items():
            term: Pos = None
            for sender in senders[j]:
                for position, origin in tags.get(sender, ()):
                    if origin != j:
                        term = earliest(term, arrival(node, position))
                        break
            self.paths[j] = term
        self._ends: dict[str, list[tuple[Position, str]]] = {}
        self._run_ends: dict[str, Pos] = {}
        self._emissions: tuple[dict[str, Position], dict[str, str]] | None = None
        self._chains: dict[str, set[str]] = {}

    def _search(self, r: str | None) -> dict[str, list[tuple[Position, str]]]:
        """Two tags (position, origin) of distinct origins per node. With `r`,
        the graph is without r, and the end node `_END + r` collects the
        arrivals at r and starts at min(N_r, batch)."""
        nodes = self.view.nodes
        successors = self.successors
        requested = self.requested
        tags: dict[str, list[tuple[Position, str]]] = {}

        def settled(name: str, origin: str) -> bool:
            found = tags.get(name)
            return found is not None and (len(found) == 2 or found[0][1] == origin)

        heap: list[tuple[Position, str, str]] = [
            (node.start, name, name)
            for name, node in nodes.items()
            if node.start is not None and name != r
        ]
        end = ""
        if r is not None:
            end = _END + r
            activation = earliest(nodes[r].next_event, nodes[r].in_flight_batch)
            if activation is not None:
                heap.append((activation, end, end))
        heapq.heapify(heap)
        while heap:
            position, name, origin = heapq.heappop(heap)
            if settled(name, origin):
                continue
            tags.setdefault(name, []).append((position, origin))
            if name == end:
                continue
            for receiver in successors[name]:
                if receiver == r:
                    if not settled(end, origin):
                        heapq.heappush(heap, (arrival(nodes[r], position), end, origin))
                elif not settled(receiver, origin):
                    node = nodes[receiver]
                    candidate = reaction(node, arrival(node, position))
                    heapq.heappush(heap, (candidate, receiver, origin))
            if name in nodes:
                for virtual in requested.get(name, ()):
                    if not settled(virtual, origin):
                        # As in `emission_bounds`: the virtual instance emits at
                        # (p.t, p.m + 2).
                        heapq.heappush(heap, (bump(position, 2), virtual, origin))
        return tags

    def run_end(self, j: str) -> Pos:
        """X_j (4.12.2)."""
        if j in self._run_ends:
            return self._run_ends[j]
        followers = self.view.edges.get(j, ())
        term: Pos = None
        for r in self.ending:
            if r == j or r not in followers:
                continue
            tags = self._ends.get(r)
            if tags is None:
                tags = self._ends[r] = self._search(r).get(_END + r, [])
            for position, origin in tags:
                if origin != j:
                    term = earliest(term, after(position))
                    break
        self._run_ends[j] = term
        return term

    def removal(self, instance: str) -> Pos:
        """R_m (4.6.3 item 2), equal to `removal_term(view, m)`.

        One search of the whole graph serves every instance: the bound of a manager
        q in the graph without m is its bound in the whole graph when the shortest
        path that gave it does not contain m, because that path is still there and
        removing a node never lowers a bound. Only an instance on that path is
        searched again without it.
        """
        managers = self.view.removers.get(instance)
        if not managers:
            return None
        if self._emissions is None:
            self._emissions = _emission_search(self.view)
        best, parent = self._emissions
        found: list[Pos] = []
        for q in managers:
            chain = self._chains.get(q)
            if chain is None:
                chain = self._chains[q] = _path_to(best, parent, q)
            if instance in chain:
                return removal_term(self.view, instance)
            found.append(best.get(q))
        earliest_request = earliest(*found)
        return None if earliest_request is None else after(earliest_request)


def _path_to(
    best: Mapping[str, Position], parent: Mapping[str, str], q: str
) -> set[str]:
    """The nodes of the shortest path that gave q its bound (none if q has none)."""
    path: set[str] = set()
    name: str | None = q if q in best else None
    while name is not None:
        path.add(name)
        name = parent.get(name)
    return path


def removal_term(view: GraphView, instance: str) -> Pos:
    """R_m of S4 4.6.3 item 2; None for components that are not dynamic instances."""
    requesters = view.removers.get(instance)
    if not requesters:
        return None
    emissions = emission_bounds(view, excluded=(instance,))
    earliest_request = earliest(*(emissions.get(q) for q in requesters))
    return None if earliest_request is None else after(earliest_request)


@dataclass(frozen=True, slots=True)
class SafeTime:
    """S_j with its terms (S4 4.6.1)."""

    value: Pos
    paths: Pos
    framework: Pos
    run_end: Pos
    removal: Pos
    cap: Pos


def safe_time(view: GraphView, j: str) -> SafeTime:
    """S_j = min(paths into j, F, X_j, R_j), also capped by `NodeView.cap`.

    The path, run-end and removal terms come from one `SharedSearch` per view.
    """
    if not view.search:
        view.search.append(SharedSearch(view))
    search = view.search[0]
    paths = search.paths[j]
    run_end = search.run_end(j)
    removal = search.removal(j)
    cap = view.nodes[j].cap
    value = earliest(paths, view.framework, run_end, removal, cap)
    return SafeTime(value, paths, view.framework, run_end, removal, cap)


def frontier(view: GraphView) -> Pos:
    """min(F, every start O_i): below it no further output can appear (4.12.4)."""
    return earliest(view.framework, *(node.start for node in view.nodes.values()))
