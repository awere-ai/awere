"""Answers a question half a second later: it keeps the `sdk.Requested` in its state and
replies from a timer, so a checkpoint in between holds the request."""

from dataclasses import dataclass, field

import awere_sdk as sdk
from fixture_schemas import AskAnswerRoot as Answer
from fixture_schemas import AskQuestionRoot as Question
from fixture_schemas import ExampleConfigRoot as Config


@dataclass
class DeferredState:
    waiting: list[sdk.Requested[Question, Answer]] = field(default_factory=list)
    served: int = 0


class Deferred(sdk.Component[Config, DeferredState]):
    lookahead = "1/10"
    deterministic = True

    question = sdk.Serve(Question, Answer, reply_port="reply")
    release = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> DeferredState:
        return DeferredState()

    @question.handler
    def on_question(
        self, ctx: sdk.Context, request: sdk.Requested[Question, Answer]
    ) -> None:
        self.state.waiting.append(request)
        ctx.set_timer(self.release, after="1/2")

    @release.handler
    def on_release(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        for request in self.state.waiting:
            self.state.served += 1
            ctx.reply(request, Answer(a=request.value.q * 2))
        self.state.waiting.clear()
