"""Counts what it receives and acknowledges every message; optionally records evidence.

The acknowledgement closes the loop, so that the sender cannot run ahead of the
receiver by more than the sink's lookahead, as a World and an Agent do."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import BLOB_DATA_SCHEMA as Blob
from fixture_schemas import SoakConfigRoot as Config
from fixture_schemas import SoakMessageRoot as Message


@dataclass
class SinkState:
    evidence: bool
    ack: bool
    seen: int = 0
    blobs: int = 0
    last: int = 0


class Sink(sdk.Component[Config, SinkState]):
    lookahead = "1/100"
    deterministic = True

    message = sdk.In(Message, name="in")
    blob = sdk.In(Blob)
    ack = sdk.Out(Message)

    def initialize(self, ctx: sdk.Context, config: Config) -> SinkState:
        return SinkState(evidence=config.evidence, ack=config.ack)

    def restore(
        self, ctx: sdk.Context, config: Config, state: SinkState, *, previous: Config
    ) -> SinkState:
        return state

    @message.handler
    def on_message(self, ctx: sdk.Context, input: sdk.Input[Message]) -> None:
        state = self.state
        state.seen += 1
        state.last = input.value.n
        if state.evidence:
            ctx.evidence({"n": state.last})
        if state.ack:
            ctx.emit(self.ack, Message(n=state.last), after="1/100")

    @blob.handler
    def on_blob(self, ctx: sdk.Context, input: sdk.Input[sdk.Object]) -> None:
        self.state.blobs += 1
