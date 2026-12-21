import awere_sdk as sdk
from adoption.schemas import Config


class Continuable(sdk.Component[Config, int]):
    network = (sdk.Need("plain.test", optional=True),)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> int:
        ctx.set_timer(self.tick, at=1)
        return 0

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state += 1
        if self.config.fetch:
            assert ctx.fetch("GET", "http://plain.test/value").status == 200
        ctx.evidence({"count": self.state})
        if self.state == 1:
            ctx.set_timer(self.tick, after=1)


class Recorded(Continuable):
    restorable = False


class Deterministic(Continuable):
    deterministic = True


class Snapshotless(Deterministic):
    restorable = False


class Network(Deterministic):
    pass
