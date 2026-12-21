import os

import awere_sdk as sdk
from offline.schemas import Config


class Fetcher(sdk.Component[Config, None]):
    deterministic = True
    network = (
        sdk.Need(
            "secure.test",
            credentials=(
                sdk.Mediated(
                    "api",
                    header="authorization",
                    prefix="Bearer ",
                    environment="API_KEY",
                ),
            ),
        ),
    )
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        ctx.set_timer(self.tick, after=1)

    @tick.handler
    async def on_tick(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        response = await ctx.fetch(
            "GET",
            "https://secure.test/credential-value",
            headers={"authorization": "Bearer " + os.environ["API_KEY"]},
        )
        if response.status != 200:
            raise sdk.Fail(f"unexpected HTTP status {response.status}")
        ctx.evidence({"ok": response.body == b'{"ok":true}'})
