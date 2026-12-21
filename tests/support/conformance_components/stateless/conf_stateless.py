"""A stateless class uses the SDK's default snapshot capability."""

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


class Stateless(sdk.Component[Config, None]):
    lookahead = "1/10"
    deterministic = True

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @inbound.handler
    def echo(self, ctx: sdk.Context, item: sdk.Input[Number]) -> None:
        ctx.emit(self.out, item.value, after="1/10")
