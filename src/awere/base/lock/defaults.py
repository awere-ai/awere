"""Defaults that planning makes explicit in the lock (spec S6 6.3, S6A A.3 Options)."""

from __future__ import annotations

from fractions import Fraction

WATCHDOG_CALLS = (
    "launch",
    "queue",
    "initialize",
    "restore",
    "advance",
    "capture",
    "close",
    "transfer_progress",
)
"""The call types of the per-instance watchdog (S6 6.3.2, S4 4.15, S5 5.10.2)."""

DIRECTORY_BYTES = 16 << 30
"""The default of `options.snapshot_directory_bytes` (S6A): the bytes of regular files
that one capture of an instance's snapshot directories may keep, 16 GiB."""

DEFAULT_WATCHDOG: dict[str, int | None] = {
    "launch": 10 * 60,
    "queue": None,
    "initialize": 10 * 60,
    "restore": 30 * 60,
    "advance": 60 * 60,
    "capture": 30 * 60,
    "close": 5 * 60,
    "transfer_progress": 5 * 60,
}
"""Wall time limits in seconds (S6A A.3, Watchdog). `None` is unbounded.
Only the framework applies `transfer_progress` (S5 5.10.2 item 6)."""

DEFAULT_PACING = Fraction(1, 10)
"""Pacing when no lookahead or sampling period is positive (S6A A.3 Options)."""


def default_pacing(periods: list[Fraction]) -> Fraction:
    """The smallest positive lookahead or sampling period, else 100 ms."""
    positive = [period for period in periods if period > 0]
    return min(positive) if positive else DEFAULT_PACING


def resolve_retry(
    *, deterministic: bool, declared: str | None, requested: str | None
) -> str:
    """The retry that applies (S2 2.3, S6 6.3.2).

    `declared` is the manifest's `retry` and `requested` the run spec's. A component
    that is not `deterministic` is never retried; otherwise the request applies, else
    the declared value, else `single_step`.
    """
    if not deterministic:
        return "none"
    if requested is not None:
        return requested
    return declared or "single_step"
