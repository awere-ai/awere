"""Requests and replies: a client that asks and waits, and a server that answers."""

from dataclasses import dataclass

import awere_sdk as sdk
from features.schemas import Answer, Config, Count, Question


@dataclass
class ClientState:
    waiting: sdk.Pending[Answer] | None = None
    total: int = 0


class Client(sdk.Component[Config, ClientState]):
    deterministic = True

    ask = sdk.Request(Question, Answer)
    count = sdk.Out(Count)
    go = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> ClientState:
        ctx.set_timer(self.go, after=config.period)
        return ClientState()

    @go.handler
    def on_go(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        pending = ctx.request(self.ask, Question(q=21), tag="life")
        self.state.waiting = pending
        ctx.wake_on_replies(pending)

    @ask.handler
    def on_answer(self, ctx: sdk.Context, reply: sdk.Reply[Answer]) -> None:
        assert reply.request == self.state.waiting
        self.state.total += reply.value.a
        ctx.emit(self.count, Count(n=self.state.total, label=str(reply.request.tag)))


class Server(sdk.Component[Config, None]):
    deterministic = True
    lookahead = "1/10"

    question = sdk.Serve(Question, Answer)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    def on_question(
        self, ctx: sdk.Context, request: sdk.Requested[Question, Answer]
    ) -> None:
        ctx.reply(request, Answer(a=request.value.q * 2), after="1/2")
