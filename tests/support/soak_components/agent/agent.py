"""An agent: answers every observation with an action after its lookahead;
`sleep_ms` (wall milliseconds per call) mimics the latency of a model call."""

import time
from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import SoakConfigRoot as Config
from fixture_schemas import SoakMessageRoot as Message


@dataclass
class AgentState:
    sleep: float
    seen: int = 0


class Agent(sdk.Component[Config, AgentState]):
    lookahead = "1/100"
    deterministic = True

    obs = sdk.In(Message)
    act = sdk.Out(Message)

    def initialize(self, ctx: sdk.Context, config: Config) -> AgentState:
        return AgentState(sleep=config.sleep_ms / 1000)

    def restore(
        self, ctx: sdk.Context, config: Config, state: AgentState, *, previous: Config
    ) -> AgentState:
        return state

    @obs.handler
    def observe(self, ctx: sdk.Context, input: sdk.Input[Message]) -> None:
        self.state.seen += 1
        if self.state.sleep:
            time.sleep(self.state.sleep)
        ctx.emit(self.act, Message(n=input.value.n), after="1/100")
