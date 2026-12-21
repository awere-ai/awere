"""Emits a large object every second (S5 5.10): 200 KB of a repeated tick byte."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import BLOB_DATA_SCHEMA as Blob
from fixture_schemas import ExampleConfigRoot as Config
from fixture_schemas import TurnObsRoot as Obs


@dataclass
class SourceState:
    n: int = 0


class Source(sdk.Component[Config, SourceState]):
    lookahead = "1/10"
    deterministic = True

    inbound = sdk.In(Obs, name="in")
    blob = sdk.Out(Blob)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> SourceState:
        ctx.set_timer(self.tick, after=1)
        return SourceState()

    def restore(
        self, ctx: sdk.Context, config: Config, state: SourceState, *, previous: Config
    ) -> SourceState:
        return state

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.n += 1
        data = bytes([self.state.n % 256]) * 200_000
        ctx.emit(self.blob, sdk.Object(data, "application/octet-stream"), after="1/10")
        ctx.set_timer(self.tick, after=1)

    @inbound.handler
    def ignore(self, ctx: sdk.Context, input: sdk.Input[Obs]) -> None:
        pass
