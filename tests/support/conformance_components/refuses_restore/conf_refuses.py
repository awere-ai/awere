"""Refuses every snapshot, its own included."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class RefusesState:
    total: int = 0


class Refuses(sdk.Component[Config, RefusesState]):
    lookahead = "1/10"
    deterministic = True

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> RefusesState:
        return RefusesState()

    def restore(
        self,
        ctx: sdk.Context,
        config: Config,
        state: RefusesState,
        *,
        previous: Config,
    ) -> RefusesState:
        raise sdk.Refuse("this component cannot be restored")

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        ctx.emit(self.out, Number(n=self.state.total), after="1/10")
