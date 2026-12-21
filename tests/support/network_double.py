"""A stand-in for the mediator's network time (S4 4.5.6, S7 7.7.1).

The mediator records each request of an execution (`run.network`); after
the fence the framework computes the call's charge from the settled records. Here a
component reports its exchanges to the double during the call, and the executor
takes the charge from the double when the call ends, so the scheduler sees network
time exactly as it will from the mediator: one number per call, through `accept`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from awere.schedule.network import Exchange, charge, recorded_charge


@dataclass
class NetworkDouble:
    """Settled exchanges by execution, and the charge they make."""

    timebase: int
    exchanges: dict[str, list[Exchange]] = field(default_factory=dict)
    charged: dict[str, int] = field(default_factory=dict)
    """The charge of every settled call, by execution."""

    def record(self, execution: str, exchanges: Iterable[Exchange]) -> None:
        self.exchanges.setdefault(execution, []).extend(exchanges)

    def settle(self, execution: str, *, measured: bool) -> int:
        """The fence: the call's exchanges are settled; its charge in ticks (C, or R
        for a measured component)."""
        settled = self.exchanges.pop(execution, [])
        value = (
            recorded_charge(settled, self.timebase)
            if measured
            else charge(settled, self.timebase)
        )
        self.charged[execution] = value
        return value

    def void(self, execution: str) -> None:
        """A failed execution's charge is void (S4 4.5.6 item 4)."""
        self.exchanges.pop(execution, None)
