"""A directory of the scratch kept in the state, and bytes beside it."""

from dataclasses import dataclass

import awere_sdk as sdk
from features.schemas import Config, Count


@dataclass
class WorkdirState:
    tree: sdk.DirectoryState
    log: sdk.FileState
    raw: bytes = b""
    shape: tuple[int, ...] = ()


class Workdir(sdk.Component[Config, WorkdirState]):
    deterministic = True
    lookahead = "1/10"

    count = sdk.Out(Count)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> WorkdirState:
        tree = ctx.scratch / "tree"
        (tree / "sub").mkdir(parents=True)
        (tree / "sub" / "a.txt").write_text("a")
        (ctx.scratch / "log.txt").write_text("")
        ctx.set_timer(self.tick, after=config.period)
        return WorkdirState(
            sdk.DirectoryState(tree), sdk.FileState(ctx.scratch / "log.txt")
        )

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        state = self.state
        state.raw += b"x"
        state.shape = (*state.shape, len(state.raw))
        (state.tree.path / f"t{len(state.raw)}.txt").write_text("t")
        with open(state.log.path, "a") as log:
            log.write("tick\n")
        files = sum(1 for p in state.tree.path.rglob("*") if p.is_file())
        ctx.emit(self.count, Count(n=files + state.log.path.read_text().count("\n")))
        ctx.set_timer(self.tick, after=1)
