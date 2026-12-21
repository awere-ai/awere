"""The JSON form's declarations: no diagnostic, and the types the
overloads give."""

from typing import assert_type

from chess_schemas import Move, WorldConfig

import awere_sdk as sdk


class Referee(sdk.Component[sdk.JsonValue, int]):
    config_schema = WorldConfig

    plain = sdk.In(Move)
    moves = sdk.In(Move, json=True)
    verdicts = sdk.Out(Move, json=True)
    typed = sdk.Out(Move)
    ask = sdk.Request(Move, Move, json=True)
    serve = sdk.Serve(Move, Move, json=True)
    typed_serve = sdk.Serve(Move, Move)

    def initialize(self, ctx: sdk.Context, config: sdk.JsonValue) -> int:
        assert_type(self.plain, sdk.BoundIn[Move])
        assert_type(self.moves, sdk.BoundIn[sdk.JsonValue])
        assert_type(self.verdicts, sdk.BoundOut[sdk.JsonValue])
        assert_type(self.typed, sdk.BoundOut[Move])
        assert_type(self.ask, sdk.BoundRequest[sdk.JsonValue, sdk.JsonValue])
        assert_type(self.serve, sdk.BoundServe[sdk.JsonValue, sdk.JsonValue])
        assert_type(self.typed_serve, sdk.BoundServe[Move, Move])
        return 0

    @plain.handler
    def on_plain(self, ctx: sdk.Context, input: sdk.Input[Move]) -> None:
        ctx.emit(self.typed, input.value)

    @moves.handler
    def on_move(self, ctx: sdk.Context, input: sdk.Input[sdk.JsonValue]) -> None:
        ctx.emit(self.verdicts, input.value)
        ctx.emit(self.verdicts, {"source": "a1", "target": ["a2", None, 1.5]})
        ctx.wake_on_replies(ctx.request(self.ask, {"source": "a1"}, tag=1))

    @ask.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[sdk.JsonValue]) -> None:
        ctx.emit(self.verdicts, reply.value)

    @serve.handler
    def on_serve(
        self, ctx: sdk.Context, request: sdk.Requested[sdk.JsonValue, sdk.JsonValue]
    ) -> None:
        ctx.reply(request, request.value)

    @typed_serve.handler
    def on_typed(self, ctx: sdk.Context, request: sdk.Requested[Move, Move]) -> None:
        ctx.reply(request, request.value)


assert_type(sdk.In(Move, json=True), sdk.In[sdk.JsonValue])
assert_type(sdk.In(Move), sdk.In[Move])
assert_type(sdk.Out(Move, json=True), sdk.Out[sdk.JsonValue])
assert_type(
    sdk.Request(Move, Move, json=True), sdk.Request[sdk.JsonValue, sdk.JsonValue]
)
assert_type(sdk.Serve(Move, Move, json=False), sdk.Serve[Move, Move])
