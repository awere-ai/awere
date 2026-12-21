"""Ticks every second and writes one evidence record naming its `name` config.

The record also quotes two citations as plain data: one external and one of an
object that no store holds. An archive must keep them exact and follow neither.
"""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ExampleConfigRoot as Config
from fixture_schemas import TurnObsRoot as Obs

EXTERNAL = {
    "scheme": "https",
    "locator": "https://evidence.invalid/cited",
    "digest": "sha256:" + "b" * 64,
    "media_type": "application/octet-stream",
    "size": 11,
}
DANGLING = {
    "scheme": "awere-object",
    "locator": "sha256:" + "a" * 64,
    "digest": "sha256:" + "a" * 64,
    "media_type": None,
    "size": 7,
}


@dataclass
class NoterState:
    note: str
    n: int = 0


class Noter(sdk.Component[Config, NoterState]):
    deterministic = True

    inbound = sdk.In(Obs, name="in")
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> NoterState:
        ctx.set_timer(self.tick, after=1)
        return NoterState(note=config.name)

    def restore(
        self, ctx: sdk.Context, config: Config, state: NoterState, *, previous: Config
    ) -> NoterState:
        return state

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        state = self.state
        state.n += 1
        ctx.evidence(
            {
                "participant": state.note,
                "n": state.n,
                "cites": EXTERNAL,
                "also": [DANGLING, EXTERNAL],
            }
        )
        ctx.set_timer(self.tick, after=1)

    @inbound.handler
    def ignore(self, ctx: sdk.Context, input: sdk.Input[Obs]) -> None:
        pass
