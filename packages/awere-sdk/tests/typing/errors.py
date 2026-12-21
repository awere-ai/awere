"""Deliberate type errors: each line marked `# error` must be reported by the type
checker, and no other line."""

from dataclasses import dataclass

from chess_schemas import Board, Move, Observation, Score, WorldConfig

import awere_sdk as sdk


@dataclass
class S:
    turn: int = 0


class World(sdk.Component[WorldConfig, S]):
    move = sdk.In(Move)
    observation = sdk.Out(Observation)
    score = sdk.Out(Score)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: WorldConfig) -> S:
        ctx.set_timer(self.tick, after=1)
        ctx.set_timer(World.tick, after=1)  # error
        return S()

    @move.handler
    def on_move(self, ctx: sdk.Context, input: sdk.Input[Move]) -> None:
        ctx.emit(self.observation, Board(turn=1))
        ctx.emit(self.observation, Move(source="a1", target="a2"))  # error
        ctx.emit(World.observation, Board(turn=1))  # error
        ctx.emit(self.move, Move(source="a1", target="a2"))  # error
        ctx.emit(self.score, 3)
        ctx.emit(self.score, "x")  # error
        Move(source="a1")  # error
        input.value.source = "b1"  # error
        ctx.evidence({1: "x"})  # error

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        pass


class Other(sdk.Component[WorldConfig, S]):
    move = sdk.In(Move)

    def initialize(self, ctx: sdk.Context, config: WorldConfig) -> int:  # error
        return 1

    @move.handler  # error
    def on_move(self, ctx: sdk.Context, input: sdk.Input[Board]) -> None:
        pass


class Asks(sdk.Component[WorldConfig, None]):
    move = sdk.In(Move)
    ask = sdk.Request(Move, Board)

    def initialize(self, ctx: sdk.Context, config: WorldConfig) -> None:
        return None

    @move.handler
    async def on_move(self, ctx: sdk.TaskContext, input: sdk.Input[Move]) -> None:
        await ctx.call(self.ask, Board(turn=1))  # error
        ctx.wake_on_any()  # error
        ctx.spawn(self.follow, "two")  # error

    @sdk.task
    async def follow(self, ctx: sdk.TaskContext, turn: int) -> None:
        ctx.evidence({"turn": turn})


class Parallel(sdk.Component[WorldConfig, None], tasks="parallel"):  # error
    def initialize(self, ctx: sdk.Context, config: WorldConfig) -> None:
        return None
