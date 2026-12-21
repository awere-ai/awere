"""Answers questions after thinking for 0.3 seconds (a float: the SDK rounds it up)."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import AskAnswerRoot as Answer
from fixture_schemas import AskQuestionRoot as Question
from fixture_schemas import ExampleConfigRoot as Config


@dataclass
class ServerState:
    served: int = 0


class Server(sdk.Component[Config, ServerState]):
    lookahead = "1/10"
    deterministic = True

    question = sdk.Serve(Question, Answer, reply_port="reply")

    def initialize(self, ctx: sdk.Context, config: Config) -> ServerState:
        return ServerState()

    def restore(
        self, ctx: sdk.Context, config: Config, state: ServerState, *, previous: Config
    ) -> ServerState:
        return state

    @question.handler
    def on_question(
        self, ctx: sdk.Context, request: sdk.Requested[Question, Answer]
    ) -> None:
        self.state.served += 1
        ctx.reply(request, Answer(a=request.value.q * 2), after=0.3)
