"""Receives objects and reports their size and first byte as a value."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import BLOB_DATA_SCHEMA as Blob
from fixture_schemas import ExampleConfigRoot as Config
from fixture_schemas import TurnObsRoot as Obs


@dataclass
class SinkState:
    seen: int = 0


class Sink(sdk.Component[Config, SinkState]):
    deterministic = True

    blob = sdk.In(Blob)
    seen = sdk.Out(Obs)

    def initialize(self, ctx: sdk.Context, config: Config) -> SinkState:
        return SinkState()

    def restore(
        self, ctx: sdk.Context, config: Config, state: SinkState, *, previous: Config
    ) -> SinkState:
        return state

    @blob.handler
    def on_blob(self, ctx: sdk.Context, input: sdk.Input[sdk.Object]) -> None:
        self.state.seen += 1
        data = input.value.data
        ctx.evidence({"size": len(data), "media_type": input.value.media_type})
        ctx.emit(self.seen, Obs(turn=len(data), action=data[0]))
