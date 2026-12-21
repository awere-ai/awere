"""Says the process id of its host: no two hosts give the same answer."""

import os
from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class HostState:
    total: int = 0


class HostDependent(sdk.Component[Config, HostState]):
    lookahead = "1/10"
    deterministic = True

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> HostState:
        return HostState()

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        ctx.emit(self.out, Number(n=os.getpid()), after="1/10")
