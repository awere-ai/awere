# --8<-- [start:declarations]
"""The world: it answers every move with an observation."""

from dataclasses import dataclass, field

import awere_sdk as sdk
from chess.schemas import Board, Move, Observation, Over, Score, WorldConfig


@dataclass
class WorldState:
    turn: int = 0
    moves: list[str] = field(default_factory=list)


class World(sdk.Component[WorldConfig, WorldState]):
    lookahead = "1/10"
    deterministic = True

    move = sdk.In(Move)
    observation = sdk.Out(Observation)
    score = sdk.Out(Score)
    start = sdk.Timer()
    openings = sdk.Data(mount="data/openings")

    def initialize(self, ctx: sdk.Context, config: WorldConfig) -> WorldState:
        self.max_turns = config.max_turns
        ctx.set_timer(self.start, after=0)
        return WorldState()

    def restore(
        self,
        ctx: sdk.Context,
        config: WorldConfig,
        state: WorldState,
        *,
        previous: WorldConfig,
    ) -> WorldState:
        self.max_turns = config.max_turns  # a derive may change it
        return state

    # --8<-- [end:declarations]

    # --8<-- [start:handlers]
    @start.handler
    def begin(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        book = self.openings.path / "book.txt"
        ctx.evidence({"openings": len(book.read_text().splitlines())})
        ctx.emit(self.observation, Board(turn=0), after="1/10")

    @move.handler
    def on_move(self, ctx: sdk.Context, input: sdk.Input[Move]) -> None:
        self.state.turn += 1
        self.state.moves.append(input.value.source + input.value.target)
        if self.state.turn >= self.max_turns:
            ctx.emit(
                self.observation,
                Over(turn=self.state.turn, winner="draw"),
                after="1/10",
            )
            ctx.emit(self.score, 0, after="1/10")
            ctx.end("done", "turn limit", after="1/10")
        else:
            ctx.emit(self.observation, Board(turn=self.state.turn), after="1/10")

    # --8<-- [end:handlers]
