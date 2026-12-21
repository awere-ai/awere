"""The recording vocabulary of a run: message levels, durability and export warnings (S7 7.6, 7.7).

The run's recording settings are the lock's (`recording`, `durability`); these types
are the values they take. History is always kept: no setting records nothing.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from awere.values.errors import ContractValidationError


class WeakerSettingWarning(UserWarning):
    """A setting weaker than the default was applied and is labelled (S7A 7A.6)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class MessageLevel(StrEnum):
    """How much of each message the journal keeps (S7 7.6.1)."""

    FULL = "full"
    DIGEST = "digest"


DEFAULT_MAX_COMMITS = 64
"""Default consistent-prefix bound on unflushed journal commits (S7 7.7)."""
DEFAULT_MAX_DELAY = 1.0
"""Default consistent-prefix bound in seconds on how long a commit stays unflushed."""


@dataclass(frozen=True, slots=True)
class ConsistentPrefix:
    """Hand records to the operating system first and flush them in batches (S7 7.7).

    Each commit's journal record is written to the operating system before its
    outputs are delivered, so a component or framework crash loses nothing.
    Records reach the disk once `max_commits` journal commits are unflushed or
    the oldest unflushed commit is `max_delay` seconds old, whichever comes
    first; a machine crash loses at most that batch, and the journal stays a
    gap-free prefix. Checkpoint publication, external-operation intents and
    transitions, failure records and run closing are flushed at once.

    Attributes:
        max_commits: Positive bound on unflushed journal commits.
        max_delay: Positive finite bound in seconds on the age of the oldest
            unflushed commit.
    """

    max_commits: int = DEFAULT_MAX_COMMITS
    max_delay: float = DEFAULT_MAX_DELAY

    def __post_init__(self) -> None:
        if type(self.max_commits) is not int or self.max_commits < 1:
            raise ContractValidationError(
                "consistent-prefix max_commits must be a positive number of commits"
            )
        if type(self.max_delay) not in (int, float) or not (
            0 < self.max_delay < math.inf
        ):
            raise ContractValidationError(
                "consistent-prefix max_delay must be a positive finite number of "
                "seconds"
            )
        object.__setattr__(self, "max_delay", float(self.max_delay))

    @property
    def raised(self) -> bool:
        """Whether either bound exceeds the default window, which tags a run."""
        return (
            self.max_commits > DEFAULT_MAX_COMMITS or self.max_delay > DEFAULT_MAX_DELAY
        )

    @property
    def tag(self) -> str:
        """Tag for the deferred configurable window (notes/DEFERRED.md §S7)."""
        return (
            "consistent-prefix durability window raised: "
            f"max_commits={self.max_commits}, max_delay={self.max_delay:g} s"
        )


type Durability = Literal["strict"] | ConsistentPrefix


__all__ = [
    "ConsistentPrefix",
    "Durability",
    "MessageLevel",
    "WeakerSettingWarning",
]
