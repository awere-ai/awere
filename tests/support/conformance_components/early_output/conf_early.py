"""Declares a lookahead of 1/10 s and answers at once."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class EarlyState:
    total: int = 0


class Early(sdk.Component[Config, EarlyState]):
    lookahead = "1/10"
    deterministic = True

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> EarlyState:
        return EarlyState()

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        ctx.emit(self.out, Number(n=self.state.total), after=0)
