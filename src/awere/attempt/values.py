"""The values of an attempt: its state, its settings, its holds and its status (S10, S7).

They are read by the controller, by the run layer and by conformance; none of them needs
the controller itself.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from fractions import Fraction
from typing import cast

from awere.attempt.snapshots import (
    Entries,
    SnapshotMemo,
)
from awere.attempt.store import cited_object_doc
from awere.attempt.views import parse_views
from awere.base.duration import format_duration, parse_duration, to_ticks
from awere.base.refusal import Refusal
from awere.base.refusal import Refused as RefusedError
from awere.schedule.model import CallRequest
from awere.values.common import CitedObjectReference


class AttemptState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused"
    HELD = "held"
    ENDED = "ended"


class RunControlRefused(RefusedError):
    """A command was refused; the refusal says what, why and the fix."""

    def __init__(self, refusal: Refusal, *more: Refusal) -> None:
        super().__init__(refusal, *more)


BOUND_CHOICES = ("largest", "smallest", "middle")
"""Which legal bound a call gets (S4 4.5.3): `largest` is the default, B."""


EAGER_POLICIES = ("never", "threshold")


@dataclass(frozen=True, slots=True)
class AttemptEngineering:
    """AttemptEngineering settings of an attempt (S6 6.5); journaled at its start.

    Results never depend on them (S4 4.14), which is what the component
    conformance suite checks by running with other settings: `bounds` picks
    the bound of each call among the legal ones, and `eager` = `threshold`
    makes eager calls (S4 4.13) of every component whose safe time is at least
    `eager_delta` ticks beyond its τ.
    """

    workers: int = 4
    backoff_base: float = 1.0
    eager: str = "never"
    eager_delta: int = 0
    bounds: str = "largest"
    views: str = "all"
    """What the attempt keeps of the views it reads: `all`, `off` or `sync=K` (S8 8.2).
    Not an engineering setting of S6 6.5: it is recorded in `run.attempt_started`, and
    `document` leaves it out."""

    def __post_init__(self) -> None:
        parse_views(self.views)
        if self.eager == "adaptive":
            raise ValueError(
                "stopped: AttemptEngineering with the eager-advance policy 'adaptive'; why: "
                "the controller implements 'never' and 'threshold' only; fix: use "
                "'threshold' with an eager_delta, or 'never'"
            )
        if self.eager not in EAGER_POLICIES:
            raise ValueError(f"unknown eager-advance policy {self.eager!r}")
        if self.bounds not in BOUND_CHOICES:
            raise ValueError(f"unknown bound choice {self.bounds!r}")
        if self.eager_delta < 0:
            raise ValueError("eager_delta is not negative")

    @classmethod
    def from_document(
        cls, document: Mapping[str, object], timebase: int
    ) -> AttemptEngineering:
        """The settings that `document` journaled (an attempt record's `engineering`),
        with `delta_min` in ticks of `timebase`. `bounds` and `backoff_base` are
        private to the tests and the conformance suite and are not journaled."""
        default = cls()
        eager = cast(str, document.get("eager_advance", default.eager))
        delta = document.get("delta_min")
        return cls(
            workers=cast(int, document.get("workers", default.workers)),
            eager=eager,
            eager_delta=0
            if delta is None
            else to_ticks(parse_duration(cast(str, delta)), timebase).ticks,
        )

    def document(self, timebase: int) -> dict[str, object]:
        """The public settings (`awere.runs.Engineering`) in seconds, as journaled."""
        document: dict[str, object] = {
            "workers": self.workers,
            "eager_advance": self.eager,
        }
        if self.eager == "threshold":
            document["delta_min"] = format_duration(
                Fraction(self.eager_delta, timebase)
            )
        return document


@dataclass
class Slot:
    """An instance's host, its baseline and its last stored snapshot."""

    host: object | None = None
    baseline: Entries = field(default_factory=dict)
    manifest: CitedObjectReference | None = None
    stored: SnapshotMemo = field(default_factory=SnapshotMemo)
    """The baseline's entries as stored, so that unchanged ones cost nothing."""


@dataclass
class OpenCall:
    """A failed call that is not being retried: held, or awaiting the end."""

    request: CallRequest
    failure: str
    sequence: int
    failed: str | None = None
    """The execution that failed, when it is a retry of `request`."""
    resume_refusal: Refusal | None = None
    """The recovery decision's reason when resuming may not reissue this call."""


@dataclass
class Hold:
    """A hold: its reason, the component and when it ends the attempt."""

    reason: Refusal
    instance: str | None
    failure: str | None
    deadline: float | None
    timeout: float | None = None
    """Seconds the hold waits for a resume before the attempt ends as failed
    (`hold_expired`); None when it waits for ever."""
    kind: str = "failure"
    """`failure`, `diverged`, `start` (a host did not start or restore), `capture`."""
    resumable: bool = True
    log: CitedObjectReference | None = None
    """The stored standard error of the failed host (owned by its failure record)."""
    log_lines: tuple[str, ...] = ()

    def document(self) -> dict[str, object]:
        return hold_document(
            self.kind,
            self.instance,
            self.failure,
            self.reason,
            resumable=self.resumable,
            log=self.log,
        )


def hold_document(
    kind: str,
    instance: str | None,
    failure: str | None,
    reason: Refusal,
    *,
    resumable: bool,
    log: CitedObjectReference | None = None,
) -> dict[str, object]:
    """A hold as recorded: the attempt record's `hold` and, with `while_held`, the
    payload of every `run.held` record (S7 7.13)."""
    return {
        "kind": kind,
        "resumable": resumable,
        "instance": instance,
        "failure": failure,
        "reason": reason.to_document(),
        "log": None if log is None else cited_object_doc(log),
    }


@dataclass(frozen=True, slots=True)
class Status:
    """The read-only view of `inspect` (S10 10.2)."""

    attempt: str
    state: str
    frontier: list[int] | None
    tau: Mapping[str, list[int] | None]
    in_flight: tuple[str, ...]
    holds: tuple[Mapping[str, object], ...]
    pending_ends: tuple[Mapping[str, object], ...]
    violations: Mapping[str, int]
    retried: int
    not_deterministic: tuple[str, ...]
    end: Mapping[str, object] | None
