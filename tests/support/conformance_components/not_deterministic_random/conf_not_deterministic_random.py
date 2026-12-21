"""Declares deterministic: false, and the scenario says deterministic, but its outputs
differ on every execution; its snapshot is complete, so a restore is faithful."""

import time
from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class RandomState:
    total: int = 0


class Random(sdk.Component[Config, RandomState]):
    lookahead = "1/10"
    deterministic = False

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> RandomState:
        return RandomState()

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        ctx.emit(
            self.out,
            Number(n=self.state.total + time.time_ns() % 1000),
            after="1/10",
        )
