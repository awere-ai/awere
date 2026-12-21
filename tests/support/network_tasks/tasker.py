"""A coroutine component that reaches the network with `ctx.fetch`: each tick starts a
task that fetches one URL, sleeps one second, fetches a second and reports both as
evidence. A task is open across the second, so a checkpoint inside it holds the task's
first exchange in its restore list (S7 7.12.5).

The run spec's config is a URL template in `name`: `{n}` is the tick, `{step}` is `a` or
`b`, and `{random}` a random token, which makes the task's first request differ when it
is re-executed."""

import secrets
from dataclasses import dataclass

import awere_sdk as sdk


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = ""
    """The URL template."""


@dataclass
class State:
    url: str = ""


IMAGE = "sha256:" + "0" * 64
"""Replaced by the digest of the test's image before the component is packed."""


class Tasker(sdk.Component[Config, State]):
    deterministic = True
    image = sdk.Image(IMAGE)
    network = (sdk.Need("plain.test", optional=True),)

    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=1)
        return State(url=config.name)

    @tick.handler
    async def on_tick(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        n = int(event.time)
        url = self.state.url
        first = await ctx.fetch(
            "GET", url.format(n=n, step="a", random=secrets.token_hex(4))
        )
        await ctx.sleep(1)
        second = await ctx.fetch("GET", url.format(n=n, step="b", random=""))
        ctx.evidence(
            {
                "tick": n,
                "a": [first.status, first.body.decode("latin-1")],
                "b": [second.status, second.body.decode("latin-1")],
            }
        )
        ctx.set_timer(self.tick, after=1)
