"""A coroutine component for the in-call clock (S4 4.5.7 item 2): at tick 1 one task
fetches two URLs with `ctx.fetch`, one after the other when the config's mode is
`sequential` and alongside (`asyncio.gather`) when it is `parallel`, and reports both
answers as evidence. `name` is `MODE TEMPLATE`, a URL template whose `{step}` is `a` or
`b`."""

import asyncio
from dataclasses import dataclass

import awere_sdk as sdk


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = ""
    """The mode and the URL template."""


@dataclass
class State:
    url: str = ""
    mode: str = ""


IMAGE = "sha256:" + "0" * 64
"""Replaced by the digest of the test's image before the component is packed."""


class Clock(sdk.Component[Config, State]):
    deterministic = True
    image = sdk.Image(IMAGE)
    network = (sdk.Need("plain.test", optional=True),)

    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=1)
        mode, _, url = config.name.partition(" ")
        return State(url=url, mode=mode)

    @tick.handler
    async def on_tick(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        a, b = (self.state.url.format(step=step) for step in ("a", "b"))
        if self.state.mode == "parallel":
            first, second = await asyncio.gather(
                ctx.fetch("GET", a), ctx.fetch("GET", b)
            )
        elif self.state.mode == "retry":
            first = await ctx.fetch("GET", a)
            second = await ctx.fetch("GET", a if first.status == 429 else b)
        else:
            first = await ctx.fetch("GET", a)
            second = await ctx.fetch("GET", b)
        ctx.evidence(
            {
                "a": [first.status, first.body.decode("latin-1")],
                "b": [second.status, second.body.decode("latin-1")],
            }
        )
