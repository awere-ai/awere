"""An agent that stays dormant until a batch of messages has arrived, then reports."""

from dataclasses import dataclass, field

import awere_sdk as sdk

from timer_driven.schemas import Config, Message, Report


@dataclass
class AgentState:
    size: int
    pending: list[int] = field(default_factory=list)
    batches: int = 0


class TimerDrivenBatchAgent(sdk.Component[Config, AgentState]):
    lookahead = "1/10"
    deterministic = True
    retry = "none"

    message = sdk.In(Message)
    report = sdk.Out(Report)

    def initialize(self, ctx: sdk.Context, config: Config) -> AgentState:
        return AgentState(size=config.batch)

    @message.handler
    def on_message(self, ctx: sdk.Context, input: sdk.Input[Message]) -> None:
        state = self.state
        state.pending.append(input.value.tick)
        if len(state.pending) < state.size:
            return
        state.batches += 1
        batch, state.pending = state.pending, []
        ctx.emit(self.report, Report(batch=batch, batches=state.batches), after="1/10")
