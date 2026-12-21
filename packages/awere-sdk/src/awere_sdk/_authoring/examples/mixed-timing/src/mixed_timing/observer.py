"""Looks at the raw ticks, but only at its sampling instants (`input_acceptance: sampled`)."""

from dataclasses import dataclass

import awere_sdk as sdk

from mixed_timing.schemas import Config, Tick


@dataclass
class ObserverState:
    seen: int = 0


class MixedTimingObserver(sdk.Component[Config, ObserverState]):
    lookahead = "0"
    deterministic = True
    retry = "none"

    tick = sdk.In(Tick)

    def initialize(self, ctx: sdk.Context, config: Config) -> ObserverState:
        return ObserverState()

    @tick.handler
    def on_tick(self, ctx: sdk.Context, input: sdk.Input[Tick]) -> None:
        self.state.seen += 1
        ctx.evidence(
            {
                "seen": self.state.seen,
                "tick": input.value.tick,
                "sent": str(input.stamp),
                "at": str(input.effective),
            }
        )
