# --8<-- [start:declarations]
"""The agent: it asks an oracle for each move."""

from dataclasses import dataclass

import awere_sdk as sdk
from chess.schemas import AgentConfig, Answer, Ask, Board, Move, Observation, Over


@dataclass
class AgentState:
    waiting: sdk.Pending[Answer] | None = None


class Agent(sdk.Component[AgentConfig, AgentState]):
    lookahead = "1/10"

    observation = sdk.In(Observation)
    move = sdk.Out(Move)
    ask = sdk.Request(Ask, Answer)  # ports ask (out, request) and ask_reply (in, reply)

    def initialize(self, ctx: sdk.Context, config: AgentConfig) -> AgentState:
        return AgentState()

    # --8<-- [end:declarations]

    # --8<-- [start:handlers]
    @observation.handler
    def on_observation(self, ctx: sdk.Context, input: sdk.Input[Observation]) -> None:
        match input.value:
            case Board() as board:
                pending = ctx.request(
                    self.ask,
                    Ask(prompt=f"turn {board.turn}"),
                    tag=board.turn,
                    after="1/10",
                )
                self.state.waiting = pending
                ctx.wake_on_replies(pending)
            case Over(winner=winner):
                ctx.end("done", winner)
            case _:
                raise sdk.Fail("unknown observation")

    @ask.handler
    def on_answer(self, ctx: sdk.Context, reply: sdk.Reply[Answer]) -> None:
        self.state.waiting = None
        text = reply.value.text
        ctx.emit(self.move, Move(source=text[:2], target=text[2:4]), after="1/10")

    # --8<-- [end:handlers]
