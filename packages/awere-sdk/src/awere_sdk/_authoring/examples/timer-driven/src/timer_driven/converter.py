"""A converter (S3 3.7): changes the representation of a tick and takes a tenth of a second."""

import awere_sdk as sdk

from timer_driven.schemas import Config, Message, Tick


class TimerDrivenConverter(sdk.Component[Config, None]):
    lookahead = "1/10"
    deterministic = True

    raw = sdk.In(Tick)
    message = sdk.Out(Message)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @raw.handler
    def convert(self, ctx: sdk.Context, item: sdk.Input[Tick]) -> None:
        ctx.emit(
            self.message, Message(converted=True, tick=item.value.tick), after="1/10"
        )
