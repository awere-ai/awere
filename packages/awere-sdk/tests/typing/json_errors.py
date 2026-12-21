"""Deliberate type errors of the JSON form: each line marked `# error` must be
reported, and no other line."""

from chess_schemas import Move, WorldConfig

import awere_sdk as sdk


class Referee(sdk.Component[sdk.JsonValue, int]):
    config_schema = WorldConfig

    moves = sdk.In(Move, json=True)
    verdicts = sdk.Out(Move, json=True)
    typed = sdk.Out(Move)
    serve = sdk.Serve(Move, Move, json=True)

    def initialize(self, ctx: sdk.Context, config: sdk.JsonValue) -> int:
        ctx.emit(self.verdicts, object())  # error
        ctx.emit(self.typed, {"source": "a1", "target": "a2"})  # error
        return 0

    @moves.handler  # error
    def on_move(self, ctx: sdk.Context, input: sdk.Input[Move]) -> None:
        ctx.emit(self.verdicts, {})

    @serve.handler  # error
    def on_serve(self, ctx: sdk.Context, request: sdk.Requested[Move, Move]) -> None:
        ctx.reply(request, request.value)
