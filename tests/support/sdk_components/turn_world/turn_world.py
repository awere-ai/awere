"""The world of the turn-based example: answers every action with the next observation."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ExampleConfigRoot as Config
from fixture_schemas import TurnActRoot as Act
from fixture_schemas import TurnObsRoot as Obs


@dataclass
class WorldState:
    turn: int = 0


class World(sdk.Component[Config, WorldState]):
    lookahead = "1/10"
    deterministic = True

    action = sdk.In(Act)
    observation = sdk.Out(Obs)
    start = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> WorldState:
        ctx.set_timer(self.start, after=0)
        return WorldState()

    @start.handler
    def on_start(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.emit(self.observation, Obs(turn=0, action=0), after="1/10")

    @action.handler
    def act(self, ctx: sdk.Context, input: sdk.Input[Act]) -> None:
        self.state.turn += 1
        ctx.emit(
            self.observation,
            Obs(turn=self.state.turn, action=input.value.action),
            after="1/10",
        )
