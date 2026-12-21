"""A world driven by its own timer: one tick per period, whatever else happens."""

from dataclasses import dataclass

import awere_sdk as sdk

from timer_driven.schemas import Config, Tick


@dataclass
class WorldState:
    period: str
    tick: int = 0


class TimerDrivenWorld(sdk.Component[Config, WorldState]):
    lookahead = "0"
    deterministic = True

    tick = sdk.Out(Tick)
    clock = sdk.Timer(name="tick")

    def initialize(self, ctx: sdk.Context, config: Config) -> WorldState:
        ctx.set_timer(self.clock, after=config.period)
        return WorldState(period=config.period)

    @clock.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.tick += 1
        ctx.emit(self.tick, Tick(tick=self.state.tick))
        ctx.set_timer(self.clock, after=self.state.period)
