"""A capture changes its later behaviour: its `snapshot()` counts the captures in the
state, and the total it says includes them. Without captures it is deterministic."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class ImpureState:
    total: int = 0
    captures: int = 0


class Impure(sdk.Component[Config, ImpureState]):
    lookahead = "1/10"
    deterministic = True

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> ImpureState:
        return ImpureState()

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        ctx.emit(
            self.out, Number(n=self.state.total + self.state.captures), after="1/10"
        )

    def snapshot(self) -> ImpureState:
        self.state.captures += 1  # a side effect: later outputs change
        return self.state
