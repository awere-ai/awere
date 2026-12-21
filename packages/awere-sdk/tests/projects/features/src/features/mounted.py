"""A data mount, read at every tick, and a file of the mount kept in the state."""

from dataclasses import dataclass

import awere_sdk as sdk
from features.schemas import Config, Count


@dataclass
class MountedState:
    notes: sdk.FileState
    ticks: int = 0


class Mounted(sdk.Component[Config, MountedState]):
    deterministic = True
    lookahead = "1/10"

    count = sdk.Out(Count)
    tick = sdk.Timer()
    notes = sdk.Data(mount="data/notes")

    def initialize(self, ctx: sdk.Context, config: Config) -> MountedState:
        ctx.set_timer(self.tick, after=config.period)
        return MountedState(notes=sdk.FileState(self.notes.path / "notes.txt"))

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.ticks += 1
        with open(self.state.notes.path, "a") as notes:
            notes.write(f"tick {self.state.ticks}\n")
        lines = self.state.notes.path.read_text().count("\n")
        ctx.emit(self.count, Count(n=lines), after="1/10")
        ctx.set_timer(self.tick, after=1)
