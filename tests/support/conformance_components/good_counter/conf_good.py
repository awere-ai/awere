"""A conforming component: adds up what it receives and says the total."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class CounterState:
    total: int = 0


class Counter(sdk.Component[Config, CounterState]):
    lookahead = "1/10"
    deterministic = True

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> CounterState:
        return CounterState()

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        ctx.emit(self.out, Number(n=self.state.total), after="1/10")
