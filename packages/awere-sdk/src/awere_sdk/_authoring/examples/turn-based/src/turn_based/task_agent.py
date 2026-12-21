"""The turn-based example's agent in the coroutine style: the same behaviour as
`TurnBasedAgent`, written as one `async def` handler whose call is a task.

The task reads the count when it starts, thinks for a quarter of a second with
`await ctx.sleep`, acts, and writes the count at its end: a write after the last await
repeats exactly when a restore re-executes the task (docs/component-authoring/tasks.md).
"""

import awere_sdk as sdk

from turn_based.agent import AgentState
from turn_based.schemas import Action, Config, Observation


# tasks="serial" is the default: one observation at a time.
class TurnBasedTaskAgent(sdk.Component[Config, AgentState], tasks="serial"):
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
        state.agent_id = config.agent_id
        return state

    @observation.handler
    async def observe(
        self, ctx: sdk.TaskContext, input: sdk.Input[Observation]
    ) -> None:
        count = self.state.count + 1  # read at the start
        ctx.evidence({"thought": count, "seen": input.value.turn})
        await ctx.sleep("1/4")  # thinks for a quarter of a second
        ctx.emit(
            self.action,
            Action(agent=self.state.agent_id, action=count, observed=input.value.turn),
        )
        self.state.count = count  # written at the end
