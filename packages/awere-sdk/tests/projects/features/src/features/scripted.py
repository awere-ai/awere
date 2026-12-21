"""Not deterministic as a class (its live backend is not), but deterministic on the
scripted configuration of its scenario, which says so."""

from dataclasses import dataclass

import awere_sdk as sdk
from features.schemas import Config, Count


@dataclass
class ScriptedState:
    ticks: int = 0


class Scripted(sdk.Component[Config, ScriptedState]):
    count = sdk.Out(Count)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> ScriptedState:
        ctx.set_timer(self.tick, after=config.period)
        return ScriptedState()

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.ticks += 1
        ctx.emit(self.count, Count(n=self.state.ticks, label="tick"), after="1/10")
        ctx.set_timer(self.tick, after=1)
