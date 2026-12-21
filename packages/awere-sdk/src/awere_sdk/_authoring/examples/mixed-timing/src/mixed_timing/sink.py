"""Consumes the converted values; it has no causal output, only evidence."""

from dataclasses import dataclass

import awere_sdk as sdk

from mixed_timing.schemas import Config, Message


@dataclass
class SinkState:
    seen: int = 0


class MixedTimingSink(sdk.Component[Config, SinkState]):
    lookahead = "0"
    deterministic = True
    retry = "none"

    message = sdk.In(Message)

    def initialize(self, ctx: sdk.Context, config: Config) -> SinkState:
        return SinkState()

    @message.handler
    def on_message(self, ctx: sdk.Context, input: sdk.Input[Message]) -> None:
        self.state.seen += 1
        ctx.evidence(
            {
                "seen": self.state.seen,
                "tick": input.value.tick,
                "at": str(input.effective),
            }
        )
