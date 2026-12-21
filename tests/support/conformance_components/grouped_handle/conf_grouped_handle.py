"""Declares deterministic: false and keeps a workspace path, a non-causal handle, in
its snapshot as a small `bytes` value: the Python SDK packs it into a gzip-compressed
group entry, where the handle check must look too."""

import os
from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


@dataclass
class HandleState:
    seen: bytes = b""


class HandleInGroup(sdk.Component[Config, HandleState]):
    lookahead = "1/10"
    deterministic = False

    inbound = sdk.In(Number, name="in")
    out = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> HandleState:
        return HandleState()

    @inbound.handler
    def echo(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.seen = str(ctx.workspace.get("data", "")).encode()
        ctx.emit(self.out, Number(n=os.getpid()), after="1/10")
