"""A conforming replier: answers every question with its double, after 0.2 seconds."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfAnswerRoot as Answer
from fixture_schemas import ConfAskRoot as Ask
from fixture_schemas import ConfConfigRoot as Config


@dataclass
class EchoState:
    served: int = 0


class Echo(sdk.Component[Config, EchoState]):
    lookahead = "1/10"
    deterministic = True

    ask = sdk.Serve(Ask, Answer, reply_port="answer")

    def initialize(self, ctx: sdk.Context, config: Config) -> EchoState:
        return EchoState()

    @ask.handler
    def on_ask(self, ctx: sdk.Context, input: sdk.Requested[Ask, Answer]) -> None:
        self.state.served += 1
        ctx.reply(input, Answer(a=input.value.q * 2), after="1/5")
