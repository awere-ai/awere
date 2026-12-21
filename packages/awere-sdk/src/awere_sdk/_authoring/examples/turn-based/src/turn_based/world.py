"""The world of the turn-based example: it answers every action with the next observation."""

from dataclasses import dataclass

import awere_sdk as sdk

from turn_based.schemas import Action, Config, Observation


@dataclass
class WorldState:
    turn: int = 0


class TurnBasedWorld(sdk.Component[Config, WorldState]):
    lookahead = "1/10"
    deterministic = True

    action = sdk.In(Action)
    observation = sdk.Out(Observation)
    start = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> WorldState:
        # Nothing happens on its own accord: the first observation comes from a timer.
        ctx.set_timer(self.start, after=0)
        return WorldState()

    @start.handler
    def on_start(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.emit(self.observation, Observation(turn=0, action=0), after="1/10")

    @action.handler
    def act(self, ctx: sdk.Context, input: sdk.Input[Action]) -> None:
        self.state.turn += 1
        ctx.emit(
            self.observation,
            Observation(turn=self.state.turn, action=input.value.action),
            after="1/10",
        )
