"""Declares deterministic: false; its snapshot forgets the total, so a restored host
captures the same as the original but continues differently."""

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


class Forgetful(sdk.Component[Config, None]):
    lookahead = "1/10"
    deterministic = False

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        self.total = 0  # transient: the snapshot (the state) holds nothing of it

    def restore(
        self, ctx: sdk.Context, config: Config, state: None, *, previous: Config
    ) -> None:
        self.total = 0

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.total += input.value.n
        ctx.emit(self.out, Number(n=self.total), after="1/10")
