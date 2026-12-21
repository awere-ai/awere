"""The JSON form: a `sdk.JsonValue` configuration and `json=True`
ports of every kind, with a package scenario that holds plain JSON values for them."""

from dataclasses import dataclass, field

import awere_sdk as sdk
from features.schemas import Config, Move


@dataclass
class JsonState:
    seen: list[sdk.JsonValue] = field(default_factory=list)


class Json(sdk.Component[sdk.JsonValue, JsonState]):
    deterministic = True
    lookahead = "1/10"

    config_schema = Config
    moves = sdk.In(Move, json=True)
    verdicts = sdk.Out(Move, json=True)
    ask = sdk.Request(Move, Move, json=True)
    serve = sdk.Serve(Move, Move, json=True)
    go = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: sdk.JsonValue) -> JsonState:
        assert isinstance(config, dict)
        ctx.set_timer(self.go, after=config["period"])
        return JsonState()

    @moves.handler
    def on_move(self, ctx: sdk.Context, input: sdk.Input[sdk.JsonValue]) -> None:
        self.state.seen.append(input.value)
        ctx.emit(self.verdicts, input.value, after="1/10")

    @go.handler
    def on_go(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.request(self.ask, {"source": "a1", "target": "a2"})

    @ask.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[sdk.JsonValue]) -> None:
        self.state.seen.append(reply.value)

    @serve.handler
    def on_serve(
        self, ctx: sdk.Context, request: sdk.Requested[sdk.JsonValue, sdk.JsonValue]
    ) -> None:
        ctx.reply(request, request.value, after="1/2")
