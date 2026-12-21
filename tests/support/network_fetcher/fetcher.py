"""A component without an image that fetches its configured URL with `ctx.fetch` on
each tick, in a task, and fails unless the answer is 200: what a conformance scenario
with `network` serves from its recorded exchanges."""

from dataclasses import dataclass

import awere_sdk as sdk


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = ""
    """The URL."""


@dataclass
class State:
    url: str = ""


class Fetcher(sdk.Component[Config, State]):
    deterministic = True
    network = (sdk.Need("plain.test"),)

    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=1)
        return State(url=config.name)

    @tick.handler
    async def on_tick(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        url = f"{self.state.url}?tick={int(event.time)}"
        if self.state.url.endswith("/handles"):
            # The workspace paths, a non-causal handle (S4 4.14) that a varied
            # re-execution changes.
            url += "&w=" + ",".join(str(path) for path in ctx.workspace.values())
        answer = await ctx.fetch("GET", url)
        if answer.status != 200:
            raise sdk.Fail(f"the fetch was answered {answer.status}: {answer.body!r}")
        ctx.evidence({"tick": int(event.time), "body": answer.body.decode("latin-1")})
        ctx.set_timer(self.tick, after=1)
