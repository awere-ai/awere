"""Graph analysis for the zero-lookahead cycle and reconvergence notices (S4 4.7.1)."""

from __future__ import annotations

import itertools
import random

from awere.lock import graph


def _cycles(edges: list[graph.Edge], zero: set[str]) -> list[list[str]]:
    nodes = {n for edge in edges for n in edge} | zero
    return graph.zero_lookahead_cycles(nodes, edges, zero)


def _pairs(edges: list[graph.Edge], zero: set[str]) -> list[graph.Edge]:
    nodes = {n for edge in edges for n in edge} | zero
    return graph.reconvergent_pairs(nodes, edges, zero)


def test_two_instance_cycle_with_zero_lookahead_is_reported_once() -> None:
    assert _cycles([("A", "B"), ("B", "A")], {"A", "B"}) == [["A", "B"]]


def test_a_cycle_through_a_positive_lookahead_is_not_zero_lookahead() -> None:
    assert _cycles([("A", "B"), ("B", "A")], {"A"}) == []
    assert _cycles([("A", "B"), ("B", "C"), ("C", "A")], {"A", "B"}) == []


def test_acyclic_graph_has_no_cycle() -> None:
    assert _cycles([("A", "B"), ("B", "C"), ("A", "C")], {"A", "B", "C"}) == []


def test_each_strongly_connected_set_is_one_notice_and_tails_are_excluded() -> None:
    edges = [
        ("A", "B"),
        ("B", "C"),
        ("C", "A"),
        ("C", "D"),
        ("D", "E"),
        ("E", "D"),
        ("X", "A"),
    ]
    assert _cycles(edges, set("ABCDEX")) == [["A", "B", "C"], ["D", "E"]]


def test_a_self_edge_is_a_cycle() -> None:
    assert _cycles([("A", "A")], {"A"}) == [["A"]]
    assert _cycles([("A", "A")], set()) == []


def test_reconvergent_example_g_to_j_and_g_via_i_to_j() -> None:
    edges = [("G", "J"), ("G", "I"), ("I", "J")]
    assert _pairs(edges, {"G", "I", "J"}) == [("G", "J")]


def test_a_delay_on_the_longer_path_removes_the_reconvergence() -> None:
    edges = [("G", "J"), ("G", "I"), ("I", "J")]
    assert _pairs(edges, {"G", "J"}) == []
    assert _pairs(edges, {"G", "I"}) == []


def test_diamond_and_parallel_connections_reconverge() -> None:
    diamond = [("G", "A"), ("G", "B"), ("A", "J"), ("B", "J")]
    assert _pairs(diamond, set("GABJ")) == [("G", "J")]
    assert _pairs([("G", "J"), ("G", "J")], {"J"}) == [("G", "J")]


def test_a_chain_and_a_tree_do_not_reconverge() -> None:
    assert _pairs([("A", "B"), ("B", "C"), ("C", "D")], set("ABCD")) == []
    assert _pairs([("A", "B"), ("A", "C"), ("C", "D")], set("ABCD")) == []


def test_reconvergence_inside_a_cycle_uses_simple_paths() -> None:
    edges = [("A", "B"), ("B", "A"), ("A", "J"), ("B", "J")]
    assert _pairs(edges, {"A", "B", "J"}) == [("A", "J"), ("B", "J")]


def _brute_pairs(edges: list[graph.Edge], zero: set[str]) -> list[graph.Edge]:
    zero_edges = [e for e in edges if e[1] in zero]
    nodes = sorted({n for e in edges for n in e})

    def count(source: str, target: str, seen: frozenset[str]) -> int:
        total = 0
        for a, b in zero_edges:
            if a != source:
                continue
            if b == target:
                total += 1
            elif b not in seen:
                total += count(b, target, seen | {b})
        return total

    return [
        (g, j)
        for j in nodes
        for g in nodes
        if g != j and count(g, j, frozenset({g})) >= 2
    ]


def test_random_graphs_agree_with_brute_force_enumeration() -> None:
    rng = random.Random(20261019)
    names = list("ABCDEF")
    for _ in range(300):
        edges = [
            edge
            for edge in itertools.product(names, names)
            if edge[0] != edge[1] and rng.random() < 0.25
        ]
        edges += [edges[0]] if edges and rng.random() < 0.2 else []
        zero = {n for n in names if rng.random() < 0.8}
        assert sorted(_pairs(edges, zero)) == sorted(_brute_pairs(edges, zero)), (
            edges,
            zero,
        )
        zero_edges = [e for e in edges if e[1] in zero]
        cycles = _cycles(edges, zero)
        mutual = {
            n
            for n in names
            if any(
                _reach(n, m, zero_edges) and _reach(m, n, zero_edges)
                for m in names
                if m != n
            )
        }
        assert {n for cycle in cycles for n in cycle} == mutual


def _reach(source: str, target: str, edges: list[graph.Edge]) -> bool:
    seen = {source}
    work = [source]
    while work:
        node = work.pop()
        for a, b in edges:
            if a == node and b not in seen:
                seen.add(b)
                work.append(b)
    return target in seen
