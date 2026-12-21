"""Emits a message on every tick; its state, messages and objects are sized by its config.

`config` (all optional): `period` (seconds between ticks), `payload` (bytes of the
`data` text of every message), `state_bytes` (a string the state keeps),
`state_items` (a map of that many small nested objects the state keeps),
`mutate` (how many of them every tick rewrites), `sleep_ms` (wall milliseconds
per tick, a model's latency), `blob_bytes` and `blob_every`
(an `sdk.Object` of that many pseudo-random bytes on the `blob` port at every
`blob_every`-th tick), `evidence` (one evidence record per tick), and `kill_at`
with `marker` (the host kills itself at that tick unless the marker file exists,
so that a catch-up replays past it).
"""

import os
import random
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import awere_sdk as sdk
from fixture_schemas import BLOB_DATA_SCHEMA as Blob
from fixture_schemas import SoakConfigRoot as Config
from fixture_schemas import SoakMessageRoot as Message


@dataclass
class EmitterState:
    config: Config
    ballast: str
    items: dict[str, dict[str, Any]]
    n: int = 0


class Emitter(sdk.Component[Config, EmitterState]):
    deterministic = True

    inbound = sdk.In(Message, name="in")
    out = sdk.Out(Message)
    blob = sdk.Out(Blob)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> EmitterState:
        ctx.set_timer(self.tick, after=config.period)
        return EmitterState(
            config=config,
            ballast="b" * config.state_bytes,
            items={
                f"k{i}": {"i": i, "tags": ["a", "b", i], "v": {"x": i, "y": str(i)}}
                for i in range(config.state_items)
            },
        )

    def restore(
        self, ctx: sdk.Context, config: Config, state: EmitterState, *, previous: Config
    ) -> EmitterState:
        return state

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        state = self.state
        config = state.config
        state.n += 1
        if config.sleep_ms:
            time.sleep(config.sleep_ms / 1000)
        kill_at = config.kill_at
        if state.n == kill_at:
            assert config.marker is not None
            if not Path(config.marker).exists():
                Path(config.marker).write_text("event")
                os.kill(os.getpid(), signal.SIGKILL)
        items = state.items
        for j in range(min(config.mutate, len(items))):
            key = f"k{(state.n * 7919 + j) % len(items)}"
            items[key] = {**items[key], "v": {"x": state.n, "y": key}}
        if config.evidence:
            ctx.evidence({"n": state.n})
        ctx.emit(self.out, Message(n=state.n, data="d" * config.payload))
        size = config.blob_bytes
        if size and state.n % config.blob_every == 0:
            data = random.Random(state.n).randbytes(size)
            ctx.emit(self.blob, sdk.Object(data, "application/octet-stream"))
        ctx.set_timer(self.tick, after=config.period)

    @inbound.handler
    def ignore(self, ctx: sdk.Context, input: sdk.Input[Message]) -> None:
        pass
