"""The agent of the turn-based example: it thinks for a quarter of a second, then acts."""

from dataclasses import dataclass

import awere_sdk as sdk

from turn_based.schemas import Action, Config, Observation


@dataclass
class AgentState:
    agent_id: str
    count: int = 0


class TurnBasedAgent(sdk.Component[Config, AgentState]):
    lookahead = "1/4"
    deterministic = True
    retry = "none"

    observation = sdk.In(Observation)
    action = sdk.Out(Action)

    def initialize(self, ctx: sdk.Context, config: Config) -> AgentState:
        return AgentState(agent_id=config.agent_id)

    def restore(
        self, ctx: sdk.Context, config: Config, state: AgentState, *, previous: Config
    ) -> AgentState:
        # The count comes from the snapshot and the name from the run's configuration,
        # so that a derive's set_config applies.
        state.agent_id = config.agent_id
        return state

    @observation.handler
    def observe(self, ctx: sdk.Context, input: sdk.Input[Observation]) -> None:
        self.state.count += 1
        ctx.evidence({"thought": self.state.count, "seen": input.value.turn})
        ctx.emit(
            self.action,
            Action(
                agent=self.state.agent_id,
                action=self.state.count,
                observed=input.value.turn,
            ),
            after="1/4",
        )
