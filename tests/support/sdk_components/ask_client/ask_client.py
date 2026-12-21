"""Asks one question and waits for the answer (requests, replies and wake_on)."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import AskAnswerRoot as Answer
from fixture_schemas import AskQuestionRoot as Question
from fixture_schemas import ExampleConfigRoot as Config


@dataclass
class ClientState:
    answer: int | None = None


class Client(sdk.Component[Config, ClientState]):
    deterministic = True

    ask = sdk.Request(Question, Answer, reply_port="answer")
    go = sdk.Timer()
    nag = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> ClientState:
        ctx.set_timer(self.go, after=1)
        ctx.set_timer(self.nag, after="11/10")
        return ClientState()

    def restore(
        self, ctx: sdk.Context, config: Config, state: ClientState, *, previous: Config
    ) -> ClientState:
        return state

    @go.handler
    def on_go(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        request = ctx.request(self.ask, Question(q=21), tag="life")
        ctx.wake_on_replies(request)

    @nag.handler
    def on_nag(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        pass  # a event fires while the client waits: the SDK re-asserts wake_on

    @ask.handler
    def answered(self, ctx: sdk.Context, reply: sdk.Reply[Answer]) -> None:
        self.state.answer = reply.value.a
        ctx.end("answered", f"{reply.request.tag}={self.state.answer}")
