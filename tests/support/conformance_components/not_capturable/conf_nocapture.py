"""Cannot be captured once it has seen three inputs."""

from dataclasses import dataclass
from typing import Any

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class NoCaptureState:
    total: int = 0
    seen: int = 0
    opaque: Any = None


class NoCapture(sdk.Component[Config, NoCaptureState]):
    lookahead = "1/10"
    deterministic = True

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> NoCaptureState:
        return NoCaptureState()

    @inbound.handler
    def add(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        state = self.state
        state.seen += 1
        state.total += input.value.n
        if state.seen >= 3:
            # A value the state format cannot hold: from now on a capture fails.
            state.opaque = object()
        ctx.emit(self.out, Number(n=state.total), after="1/10")
