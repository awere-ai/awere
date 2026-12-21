"""Engineering settings of an attempt: what may differ without changing results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from awere.attempt import values
from awere.base.duration import (
    DurationError,
    format_duration,
    parse_duration,
    to_ticks,
)
from awere.base.refusing import refuse
from awere.lock.runspec import EngineeringSettings

EAGER_POLICIES = ("never", "threshold")


@dataclass(frozen=True, slots=True)
class Engineering:
    """Settings of an attempt that never change the run's results (S6 6.5, S4 4.14).

    A run spec states them under `engineering`; `start` takes them from the plan
    unless given others, and `restore` and `derive` reuse what the source attempt
    journaled. Each attempt journals the settings it used.
    """

    workers: int = 4
    """Calls in flight at most."""
    eager_advance: Literal["never", "threshold"] = "never"
    """`threshold` makes eager calls (S4 4.13) of every component whose safe time is
    at least `delta_min` beyond its τ."""
    delta_min: str | None = None
    """For `threshold`: a duration in seconds, written `n` or `n/d` as in the run
    spec."""

    def __post_init__(self) -> None:
        stopped = "use of Engineering settings"
        if (
            isinstance(self.workers, bool)
            or not isinstance(self.workers, int)
            or self.workers < 1
        ):
            refuse(
                "engineering_invalid",
                stopped,
                f"workers {self.workers!r} is not a positive number",
                "give at least one worker",
            )
        if self.eager_advance == "adaptive":
            refuse(
                "engineering_invalid",
                f"{stopped} with the eager-advance policy 'adaptive'",
                "the controller implements 'never' and 'threshold' only",
                "use 'threshold' with a delta_min, or 'never'",
            )
        if self.eager_advance not in EAGER_POLICIES:
            refuse(
                "engineering_invalid",
                stopped,
                f"unknown eager-advance policy {self.eager_advance!r}",
                "use 'never' or 'threshold'",
            )
        if (self.eager_advance == "threshold") != (self.delta_min is not None):
            refuse(
                "engineering_invalid",
                stopped,
                "exactly the 'threshold' policy has a delta_min",
                "give delta_min with 'threshold', and none with 'never'",
            )
        if self.delta_min is not None:
            try:
                parse_duration(self.delta_min)
            except (DurationError, TypeError, AttributeError) as error:
                refuse(
                    "engineering_invalid",
                    stopped,
                    f"delta_min {self.delta_min!r} is not a duration: {error}",
                    "write the duration in seconds as 'n' or 'n/d'",
                )


def spec_engineering(settings: EngineeringSettings) -> Engineering:
    """The attempt settings a run spec asks for (S6 6.5)."""
    default = Engineering()
    workers = default.workers if settings.workers is None else settings.workers
    eager = settings.eager_advance
    if eager.policy == "threshold":
        assert eager.delta_min is not None
        return Engineering(workers, "threshold", format_duration(eager.delta_min))
    return Engineering(workers)


def attempt_engineering(
    engineering: Engineering | values.AttemptEngineering | None, timebase: int
) -> values.AttemptEngineering | None:
    """The controller's settings for `engineering`, with `delta_min` in ticks of
    `timebase` (rounded up).

    This is the private hook of conformance and the tests: the controller's own
    `Engineering` (`bounds`, `eager_delta` in ticks, `backoff_base`) passes through.
    """
    if engineering is None or isinstance(engineering, values.AttemptEngineering):
        return engineering
    if engineering.eager_advance == "threshold":
        assert engineering.delta_min is not None
        return values.AttemptEngineering(
            workers=engineering.workers,
            eager="threshold",
            eager_delta=to_ticks(parse_duration(engineering.delta_min), timebase).ticks,
        )
    return values.AttemptEngineering(workers=engineering.workers)
