"""Keeps one list in two places of its state: the default snapshot refuses that, since a
restore would make two lists of it (S2 2.7), so the first capture fails."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class AliasedState:
    total: int
    seen: list[int]
    also: dict[str, list[int]]


class Aliased(sdk.Component[Config, AliasedState]):
    lookahead = "1/10"
    deterministic = True

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> AliasedState:
        shared: list[int] = []
        return AliasedState(total=0, seen=shared, also={"again": shared})

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        self.state.seen.append(input.value.n)
        ctx.emit(self.out, Number(n=self.state.total), after="1/10")
