import awere_sdk as sdk
from awere_sdk.testing import Driver


@sdk.schema(id="example.status.config")
class Config(sdk.Struct):
    pass


class Status(sdk.Component[Config, None]):
    network = (sdk.Need("api.example.org"),)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        ctx.set_timer(self.tick, after=0)

    @tick.handler
    async def status(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        reply = await ctx.fetch("GET", "https://api.example.org/v1/status")
        ctx.evidence({"ok": reply.body == b'{"ok":true}'})


def provider(request: sdk.FetchRequest) -> sdk.Fetched:
    assert (request.route, request.method, request.path) == (
        "api.example.org",
        "GET",
        "/v1/status",
    )
    return sdk.Fetched(200, (("content-type", "application/json"),), b'{"ok":true}')


with Driver(Status, config=Config(), network=provider, check_restore=True) as driver:
    driver.run_until(1)
    assert driver.evidence == [{"ok": True}]
