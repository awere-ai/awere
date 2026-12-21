"""Eager-advance policies (S4 4.13).

A policy is an engineering setting outside the lock. With durations declared in logical time it
changes only wall speed, never results (4.14). `never` is the default and
`threshold` is implemented; `adaptive` is not (planning refuses it, S4 4.13).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from awere.logical_time.position import Position


@dataclass(frozen=True, slots=True)
class EagerCandidate:
    """A component with a declared duration with no event before its safe time.

    `limit` is the largest bound an eager call may receive: min(S_j, N_j).
    """

    name: str
    tau: Position
    safe: Position | None
    next_event: Position | None
    limit: Position | None


class EagerPolicy(Protocol):
    """Chooses eager calls; the engine checks every chosen bound."""

    def select(
        self, candidates: Sequence[EagerCandidate]
    ) -> list[tuple[str, Position]]:
        """Return (component, bound) pairs, each bound in (τ_j, limit]."""
        ...


@dataclass(frozen=True, slots=True)
class Never:
    """`never` (default): no eager advance."""

    def select(
        self, candidates: Sequence[EagerCandidate]
    ) -> list[tuple[str, Position]]:
        return []


@dataclass(frozen=True, slots=True)
class Threshold:
    """`threshold(Δ_min)` (S4 4.13): eager-advance j when S_j.t − τ_j.t ≥ Δ_min.

    Each eager call gets the largest legal bound, min(S_j, N_j); a candidate whose
    limit is infinite is skipped, because an eager call needs a finite bound.
    """

    delta: int

    def select(
        self, candidates: Sequence[EagerCandidate]
    ) -> list[tuple[str, Position]]:
        chosen: list[tuple[str, Position]] = []
        for candidate in candidates:
            if candidate.limit is None:
                continue
            safe = candidate.safe
            if safe is None or safe.t_ticks - candidate.tau.t_ticks >= self.delta:
                chosen.append((candidate.name, candidate.limit))
        return chosen
