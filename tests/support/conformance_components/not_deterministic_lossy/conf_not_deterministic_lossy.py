"""Declares deterministic: false; its restore forgets what the snapshot holds."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class LossyState:
    total: int = 0


class Lossy(sdk.Component[Config, LossyState]):
    lookahead = "1/10"
    deterministic = False

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> LossyState:
        return LossyState()

    def restore(
        self, ctx: sdk.Context, config: Config, state: LossyState, *, previous: Config
    ) -> LossyState:
        state.total = 0
        return state

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        ctx.emit(self.out, Number(n=self.state.total), after="1/10")
