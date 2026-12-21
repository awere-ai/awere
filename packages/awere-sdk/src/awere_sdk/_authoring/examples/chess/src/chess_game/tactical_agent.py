"""A chess policy that prefers checks, then captures, then the first legal move."""

from dataclasses import dataclass

import awere_sdk as sdk
import chess

from chess_game.schemas import Action, Observation, TacticalConfig


@dataclass
class TacticalState:
    think: str


class TacticalAgent(sdk.Component[TacticalConfig, TacticalState]):
    lookahead = "1/10"
    deterministic = True
    retry = "none"

    observation = sdk.In(Observation)
    action = sdk.Out(Action)

    def initialize(self, ctx: sdk.Context, config: TacticalConfig) -> TacticalState:
        return TacticalState(think=config.think)

    @observation.handler
    def observe(self, ctx: sdk.Context, input: sdk.Input[Observation]) -> None:
        observation = input.value
        board = chess.Board(observation.position)
        moves = [chess.Move.from_uci(text) for text in observation.legal_moves]
        checks = [move for move in moves if board.gives_check(move)]
        captures = [move for move in moves if board.is_capture(move)]
        move = (checks or captures or moves)[0]
        ctx.emit(self.action, Action(move=move.uci()), after=self.state.think)
