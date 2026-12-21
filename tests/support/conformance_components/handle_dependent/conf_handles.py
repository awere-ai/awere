"""Branches on the workspace paths, a non-causal handle (S2 2.4 item 4)."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class HandleState:
    total: int = 0


class HandleDependent(sdk.Component[Config, HandleState]):
    lookahead = "1/10"
    deterministic = True

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> HandleState:
        return HandleState()

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        scale = 2 if ctx.workspace else 1
        ctx.emit(self.out, Number(n=self.state.total * scale), after="1/10")
