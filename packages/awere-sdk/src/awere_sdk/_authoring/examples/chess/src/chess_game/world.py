"""The chess world: standard chess, one side to move, and a game that always ends.

Its state is plain data: the starting position, the moves played so far in UCI
notation, and a few counters. The board is rebuilt from them when it is needed, so every
boundary between two calls can be captured and restored (S2 2.7). Each move is also
written as an evidence record (S2 2.8).
"""

from dataclasses import dataclass, field

import awere_sdk as sdk
import chess

from chess_game.schemas import Action, Observation, WorldConfig


def side_name(color: chess.Color) -> str:
    return "white" if color == chess.WHITE else "black"


@dataclass
class WorldState:
    initial_fen: str
    maximum_plies: int
    moves: list[str] = field(default_factory=list)
    legality_failures: int = 0
    forced_result: str | None = None
    termination_reason: str = "ongoing"


class ChessWorld(sdk.Component[WorldConfig, WorldState]):
    lookahead = "1/10"
    deterministic = True

    white_action = sdk.In(Action)
    black_action = sdk.In(Action)
    white_observation = sdk.Out(Observation)
    black_observation = sdk.Out(Observation)
    start = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: WorldConfig) -> WorldState:
        initial_fen = config.initial_fen or chess.STARTING_FEN
        chess.Board(initial_fen)  # a bad position fails the instance at once
        ctx.set_timer(self.start, after=0)
        return WorldState(initial_fen=initial_fen, maximum_plies=config.maximum_plies)

    # The game ----------------------------------------------------------------------------

    def board(self) -> chess.Board:
        board = chess.Board(self.state.initial_fen)
        for move in self.state.moves:
            board.push_uci(move)
        return board

    def result(self, board: chess.Board) -> str:
        if self.state.forced_result is not None:
            return self.state.forced_result
        return board.result(claim_draw=True)

    def terminal(self, board: chess.Board) -> bool:
        return (
            self.state.forced_result is not None
            or board.outcome(claim_draw=True) is not None
        )

    @start.handler
    def on_start(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        board = self.board()
        outcome = board.outcome(claim_draw=True)
        if outcome is not None:
            self.state.termination_reason = outcome.termination.name.lower()
            ctx.end("game_over", outcome.result(), after="1/10")
            return
        self.observe(ctx, board)

    @white_action.handler
    def white(self, ctx: sdk.Context, input: sdk.Input[Action]) -> None:
        self.act(ctx, "white", input.value)

    @black_action.handler
    def black(self, ctx: sdk.Context, input: sdk.Input[Action]) -> None:
        self.act(ctx, "black", input.value)

    def act(self, ctx: sdk.Context, side: str, action: Action) -> None:
        state = self.state
        board = self.board()
        if self.terminal(board):
            return  # an action that arrives after the game is over changes nothing
        if side != side_name(board.turn):
            self.forfeit(side, "inactive_side_action")
        else:
            try:
                move = chess.Move.from_uci(action.move)
            except ValueError:
                move = None
            if move is None:
                self.forfeit(side, "invalid_uci")
            elif move not in board.legal_moves:
                self.forfeit(side, "illegal_move")
            else:
                board.push(move)
                state.moves.append(move.uci())
                outcome = board.outcome(claim_draw=True)
                if outcome is not None:
                    state.termination_reason = outcome.termination.name.lower()
                elif len(state.moves) >= state.maximum_plies:
                    state.forced_result = "1/2-1/2"
                    state.termination_reason = "maximum_plies"
        ctx.evidence(
            {
                "ply": len(state.moves),
                "move": state.moves[-1] if state.moves else "",
                "position": board.fen(en_passant="fen"),
                "side_to_move": side_name(board.turn),
                "result": self.result(board),
                "termination_reason": state.termination_reason,
            }
        )
        if self.terminal(board):
            # The world ends the run; the lock declares it `run_ending` (S2 2.6).
            ctx.end("game_over", self.result(board), after="1/10")
        else:
            self.observe(ctx, board)

    def forfeit(self, acting_side: str, reason: str) -> None:
        self.state.legality_failures += 1
        self.state.forced_result = "0-1" if acting_side == "white" else "1-0"
        self.state.termination_reason = reason

    def observe(self, ctx: sdk.Context, board: chess.Board) -> None:
        """Tell the side to move what it needs to choose (the other side is told nothing)."""
        side = side_name(board.turn)
        moves = self.state.moves
        observation = Observation(
            position=board.fen(en_passant="fen"),
            side_to_move=side,
            legal_moves=sorted(move.uci() for move in board.legal_moves),
            result=self.result(board),
            ply=len(moves),
            recent_move=moves[-1] if moves else None,
        )
        port = self.white_observation if side == "white" else self.black_observation
        ctx.emit(port, observation, after="1/10")
