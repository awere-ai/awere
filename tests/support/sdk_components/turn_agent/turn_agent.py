"""The agent of the turn-based example: thinks for a quarter of a second, then acts."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ExampleConfigRoot as Config
from fixture_schemas import TurnActRoot as Act
from fixture_schemas import TurnObsRoot as Obs


@dataclass
class AgentState:
    name: str
    count: int = 0


class Agent(sdk.Component[Config, AgentState]):
    lookahead = "1/10"
    deterministic = True
    retry = "none"

    observation = sdk.In(Obs)
    action = sdk.Out(Act)

    def initialize(self, ctx: sdk.Context, config: Config) -> AgentState:
        return AgentState(name=config.name)

    def restore(
        self, ctx: sdk.Context, config: Config, state: AgentState, *, previous: Config
    ) -> AgentState:
        state.name = config.name
        return state

    @observation.handler
    def observe(self, ctx: sdk.Context, input: sdk.Input[Obs]) -> None:
        state = self.state
        state.count += 1
        ctx.evidence({"thought": state.count, "seen": input.value.turn})
        action = Act(agent=state.name, action=state.count, observed=input.value.turn)
        ctx.emit(self.action, action, after="1/4")
