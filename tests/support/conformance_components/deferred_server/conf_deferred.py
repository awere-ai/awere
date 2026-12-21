"""A conforming replier that answers in a later batch: it keeps each `sdk.Requested` in
its state and replies from a timer, so its capture holds the requests."""

from dataclasses import dataclass, field

import awere_sdk as sdk
from fixture_schemas import ConfAnswerRoot as Answer
from fixture_schemas import ConfAskRoot as Ask
from fixture_schemas import ConfConfigRoot as Config


@dataclass
class DeferredState:
    waiting: list[sdk.Requested[Ask, Answer]] = field(default_factory=list)
    served: int = 0


class Deferred(sdk.Component[Config, DeferredState]):
    lookahead = "1/10"
    deterministic = True

    ask = sdk.Serve(Ask, Answer, reply_port="answer")
    release = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> DeferredState:
        return DeferredState()

    @ask.handler
    def on_ask(self, ctx: sdk.Context, input: sdk.Requested[Ask, Answer]) -> None:
        self.state.waiting.append(input)
        ctx.set_timer(self.release, after="1/2")

    @release.handler
    def on_release(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        for request in self.state.waiting:
            self.state.served += 1
            ctx.reply(request, Answer(a=request.value.q * 2))
        self.state.waiting.clear()
