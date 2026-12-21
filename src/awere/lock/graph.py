"""Graph analysis for the planning notices of S4 4.7.1.

The graphs are over instance names. A connection is an edge; parallel edges are kept,
because two connections between the same instances are two paths. An edge is
**zero-delay** when its receiver has lookahead 0 (S4 4.4.1): an input then lets the
receiver emit in the next microstep of the same instant.

Both analyses use the zero-delay edges only:
- a **zero-lookahead cycle** is a strongly connected set of at least two instances
  (or one instance with a self edge) in the zero-delay graph. Reporting each
  strongly connected set once names every such cycle's members without listing the
  exponentially many elementary cycles;
- **reconvergent zero-delay paths** are two different simple paths from one instance
  G to another instance J in the zero-delay graph. Inputs from G then reach J at one
  instant along paths of different causal depth.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence

type Edge = tuple[str, str]


def zero_delay_edges(
    edges: Iterable[Edge], zero_lookahead: Collection[str]
) -> list[Edge]:
    """The edges whose receiver has lookahead 0."""
    return [(source, target) for source, target in edges if target in zero_lookahead]


def strongly_connected(nodes: Iterable[str], edges: Iterable[Edge]) -> list[list[str]]:
    """Strongly connected components (Tarjan, iterative), each sorted, in sorted order."""
    successors: dict[str, list[str]] = defaultdict(list)
    for source, target in edges:
        successors[source].append(target)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    components: list[list[str]] = []
    counter = 0
    for root in sorted(set(nodes)):
        if root in index:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, position = work.pop()
            if position == 0:
                index[node] = low[node] = counter
                counter += 1
                stack.append(node)
                on_stack.add(node)
            children = successors[node]
            if position < len(children):
                work.append((node, position + 1))
                child = children[position]
                if child not in index:
                    work.append((child, 0))
                elif child in on_stack:
                    low[node] = min(low[node], index[child])
                continue
            if low[node] == index[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                components.append(sorted(component))
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return sorted(components)


def zero_lookahead_cycles(
    nodes: Iterable[str], edges: Sequence[Edge], zero_lookahead: Collection[str]
) -> list[list[str]]:
    """The strongly connected sets of the zero-delay graph that contain a cycle."""
    zero = zero_delay_edges(edges, zero_lookahead)
    self_loops = {source for source, target in zero if source == target}
    return [
        component
        for component in strongly_connected(nodes, zero)
        if len(component) > 1 or component[0] in self_loops
    ]


def _reaches(target: str, edges: Iterable[Edge]) -> set[str]:
    """Nodes with a path to `target` (including `target`)."""
    predecessors: dict[str, list[str]] = defaultdict(list)
    for source, node in edges:
        predecessors[node].append(source)
    seen = {target}
    work = [target]
    while work:
        for source in predecessors[work.pop()]:
            if source not in seen:
                seen.add(source)
                work.append(source)
    return seen


def _two_paths(
    source: str, target: str, edges: Sequence[Edge], useful: set[str]
) -> bool:
    """Whether at least two different simple paths lead from `source` to `target`.

    Paths are sequences of edges, so parallel edges give different paths. The search
    stops at the second path; nodes that cannot reach `target` are not entered.
    """
    out: dict[str, list[str]] = defaultdict(list)
    for edge_source, edge_target in edges:
        if edge_target in useful:
            out[edge_source].append(edge_target)
    found = 0
    visiting = {source}

    def walk(node: str) -> bool:
        nonlocal found
        for child in out[node]:
            if child == target:
                found += 1
                if found == 2:
                    return True
            elif child not in visiting:
                visiting.add(child)
                if walk(child):
                    return True
                visiting.discard(child)
        return False

    return walk(source)


def reconvergent_pairs(
    nodes: Iterable[str], edges: Sequence[Edge], zero_lookahead: Collection[str]
) -> list[Edge]:
    """The pairs (G, J) joined by two different simple zero-delay paths.

    Sorted by receiver J, then by sender G.
    """
    zero = zero_delay_edges(edges, zero_lookahead)
    result: list[Edge] = []
    for receiver in sorted(set(nodes)):
        upstream = _reaches(receiver, zero)
        for sender in sorted(upstream - {receiver}):
            if _two_paths(sender, receiver, zero, upstream):
                result.append((sender, receiver))
    return result
