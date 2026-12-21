"""A converter with a latency of one second (its declared lookahead)."""

import awere_sdk as sdk

from mixed_timing.schemas import Config, Message, Tick


class MixedTimingConverter(sdk.Component[Config, None]):
    lookahead = "1"
    deterministic = True

    raw = sdk.In(Tick)
    message = sdk.Out(Message)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @raw.handler
    def convert(self, ctx: sdk.Context, item: sdk.Input[Tick]) -> None:
        ctx.emit(self.message, Message(converted=True, tick=item.value.tick), after=1)
