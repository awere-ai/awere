"""A run-ending World: ticks every `period`, sends an observation to its agents
and ends the run at tick `end_at` (0: never); counts the actions it receives."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import SoakConfigRoot as Config
from fixture_schemas import SoakMessageRoot as Message


@dataclass
class WorldState:
    period: str
    end_at: int
    n: int = 0
    actions: int = 0


class World(sdk.Component[Config, WorldState]):
    lookahead = "1/100"
    deterministic = True

    act = sdk.In(Message)
    obs = sdk.Out(Message)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> WorldState:
        ctx.set_timer(self.tick, after=config.period)
        return WorldState(period=config.period, end_at=config.end_at)

    def restore(
        self, ctx: sdk.Context, config: Config, state: WorldState, *, previous: Config
    ) -> WorldState:
        return state

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        state = self.state
        state.n += 1
        ctx.emit(self.obs, Message(n=state.n))
        if state.end_at and state.n >= state.end_at:
            ctx.end("done", f"tick {state.n}")
        else:
            ctx.set_timer(self.tick, after=state.period)

    @act.handler
    def on_act(self, ctx: sdk.Context, input: sdk.Input[Message]) -> None:
        self.state.actions += 1
