"""Ticks every second and emits its count; it can fail once, on a chosen tick.

`config`: `mode` (`none`, `error`, `exit`, `hang` or `violate`), `at` (the tick
that fails), `marker` (a file: the fault fires only while it is absent, so a
retried call succeeds; without a marker every host fails at that tick) and `bulk`
(bytes of state the component keeps, so that its snapshot is large).
"""

import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path

import awere_sdk as sdk
from awere_sdk._schemas import root_of
from fixture_schemas import ChaosConfigRoot as Config
from fixture_schemas import TurnObsRoot as Obs

_obs = root_of(Obs)
assert _obs is not None
# The `out` port declares turn.obs, but its values reach the engine unchecked: the
# `violate` mode sends a value that breaks the schema, which the framework must catch.
UncheckedObs = sdk.alias(
    _obs.id, _obs.version, sdk.JsonValue, source_digest=_obs.source_digest
)


@dataclass
class ChaosState:
    n: int
    mode: str
    at: int
    marker: str | None
    blob: str


class Chaos(sdk.Component[Config, ChaosState]):
    deterministic = True

    inbound = sdk.In(Obs, name="in")
    out = sdk.Out(UncheckedObs)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> ChaosState:
        ctx.set_timer(self.tick, after=1)
        return ChaosState(
            n=0,
            mode=config.mode,
            at=config.at,
            marker=config.marker,
            blob="x" * config.bulk,
        )

    def restore(
        self, ctx: sdk.Context, config: Config, state: ChaosState, *, previous: Config
    ) -> ChaosState:
        return state

    def armed(self) -> bool:
        if self.state.marker is None:
            return True
        marker = Path(self.state.marker)
        if marker.exists():
            return False
        marker.write_text("fired")
        return True

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        state = self.state
        state.n += 1
        ctx.evidence({"n": state.n})
        if state.n == state.at and state.mode != "none" and self.armed():
            if state.mode == "error":
                raise RuntimeError(f"failing at tick {state.n}")
            if state.mode == "exit":
                os.kill(os.getpid(), signal.SIGKILL)
            if state.mode == "hang":
                time.sleep(3600)
            if state.mode == "violate":
                ctx.emit(self.out, {"turn": "not a number", "action": 0})
                return
        ctx.emit(self.out, {"turn": state.n, "action": 0})
        ctx.set_timer(self.tick, after=1)

    @inbound.handler
    def ignore(self, ctx: sdk.Context, input: sdk.Input[Obs]) -> None:
        pass
