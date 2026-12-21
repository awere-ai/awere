"""A well-typed example component: no diagnostic."""

from dataclasses import dataclass, field

from chess_schemas import Board, Move, Observation, Over, Score, WorldConfig

import awere_sdk as sdk


@dataclass
class WorldState:
    turn: int = 0
    moves: list[str] = field(default_factory=list)
    waiting: sdk.Pending[Move] | None = None


class World(sdk.Component[WorldConfig, WorldState]):
    lookahead = "1/10"
    deterministic = True

    move = sdk.In(Move)
    observation = sdk.Out(Observation)
    score = sdk.Out(Score)
    start = sdk.Timer()
    openings = sdk.Data(mount="data/openings")
    ask = sdk.Request(Move, Move)
    api_key = sdk.Credential(use="insecure_plaintext", scope="api.example.org")

    def initialize(self, ctx: sdk.Context, config: WorldConfig) -> WorldState:
        ctx.set_timer(self.start, after=0, key="first")
        return WorldState()

    @start.handler
    def begin(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        book = self.openings.path / "book.txt"
        ctx.emit(self.observation, Board(turn=0), after="1/10")
        ctx.evidence({"book": book.name, "key": event.key})
        pending = ctx.request(self.ask, Move(source="a1", target="a2"), tag=1)
        self.state.waiting = pending
        ctx.wake_on_replies(pending)

    @ask.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[Move]) -> None:
        assert reply.request == self.state.waiting
        ctx.insecure_credential(self.api_key)

    @move.handler
    def on_move(self, ctx: sdk.Context, input: sdk.Input[Move]) -> None:
        self.state.turn += 1
        self.state.moves.append(input.value.source + input.value.target)
        if self.state.turn >= 200:
            ctx.emit(self.observation, Over(turn=self.state.turn, winner="draw"))
            ctx.emit(self.score, 0)
            ctx.end("done", "turn limit")
        else:
            ctx.emit(self.observation, Board(turn=self.state.turn), after="1/10")


class Oracle(sdk.Component[WorldConfig, None]):
    ask = sdk.Serve(Move, Move)

    def initialize(self, ctx: sdk.Context, config: WorldConfig) -> None:
        return None

    @ask.handler
    def answer(self, ctx: sdk.Context, request: sdk.Requested[Move, Move]) -> None:
        ctx.reply(request, Move(source="e2", target="e4"), after="1/2")


class Asker(sdk.Component[WorldConfig, None], tasks="concurrent"):
    """The coroutine style: tasks that await calls, sleep and spawn."""

    move = sdk.In(Move)
    ask = sdk.Request(Move, Board)
    observation = sdk.Out(Observation)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: WorldConfig) -> None:
        ctx.set_timer(self.tick, after=1)

    @move.handler
    async def on_move(self, ctx: sdk.TaskContext, input: sdk.Input[Move]) -> None:
        board = await ctx.call(self.ask, input.value)
        await ctx.sleep("1/2")
        ctx.emit(self.observation, Board(turn=board.turn))
        ctx.spawn(self.follow, board.turn)

    @tick.handler
    async def on_tick(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        await ctx.call(self.ask, Move(source="a1", target="a2"), after="1/10")

    @sdk.task
    async def follow(self, ctx: sdk.TaskContext, turn: int) -> None:
        ctx.evidence({"turn": turn, "at": str(ctx.now)})
