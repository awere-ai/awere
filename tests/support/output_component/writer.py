"""Writes results into an output directory (S11 11.3): a file, a link, a FIFO and an
executable, and a counter that a restore must give back."""

import os
from dataclasses import dataclass

import awere_sdk as sdk

os.umask(0o022)  # the modes of the files that the tests expect


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = "plain"
    """`plain`; `badlink`: a link to a non-UTF-8 name; `badroot`: a linked output root
    (refused at the end); `crash`: end the host at the third tick."""


@dataclass
class State:
    ticks: int = 0


class Writer(sdk.Component[Config, State]):
    deterministic = True
    output_directories = ("results", "extra/deep")
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=1)
        return State()

    @tick.handler
    def on_tick(self, ctx, event) -> None:
        state = self.state
        state.ticks += 1
        results = os.path.join(str(ctx.scratch), "results")
        if self.config.name == "crash" and state.ticks == 3:
            os._exit(9)
        os.makedirs(os.path.join(results, "sub"), exist_ok=True)
        os.makedirs(os.path.join(results, "empty"), exist_ok=True)
        with open(os.path.join(results, "counter"), "w") as stream:
            stream.write(str(state.ticks))
        with open(os.path.join(results, "log.txt"), "a") as stream:
            stream.write(f"tick {state.ticks}\n")
        with open(os.path.join(results, "sub", "data.bin"), "wb") as stream:
            stream.write(bytes(range(state.ticks)))
        if state.ticks == 1:
            with open(os.path.join(results, "run.sh"), "w") as stream:
                stream.write("#!/bin/sh\n")
            os.chmod(os.path.join(results, "run.sh"), 0o755)
            os.symlink("counter", os.path.join(results, "latest"))
            os.mkfifo(os.path.join(results, "pipe"), 0o640)
            if self.config.name == "badlink":
                os.symlink(b"bad\xff", b"results/bad")
                with open(b"results/bad\xff", "wb") as stream:
                    stream.write(b"raw")
            elif self.config.name == "badroot":
                os.rename(results, results + "-real")
                os.symlink("results-real", results)
        ctx.set_timer(self.tick, after=1)
