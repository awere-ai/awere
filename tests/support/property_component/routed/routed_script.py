"""Fixed routed manifest variant: tasks cannot share a manifest with wake_on."""

import secrets

import awere_sdk as sdk
from property_script import Config, State, Value


class Routed(sdk.Component[Config, State]):
    deterministic = True
    lookahead = 0
    network = (sdk.Need("plain.test"),)
    outgoing = sdk.Out(Value)
    fetch_tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        if config.actions:
            ctx.set_timer(self.fetch_tick, at=config.actions[0].at)
        return State()

    def restore(
        self, ctx: sdk.Context, config: Config, state: State, *, previous: Config
    ) -> State:
        return state

    def next(self, ctx: sdk.TaskContext) -> None:
        self.state.cursor += 1
        if self.state.cursor < len(self.config.actions):
            ctx.set_timer(self.fetch_tick, at=self.config.actions[self.state.cursor].at)

    @fetch_tick.handler
    async def on_fetch(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        # The cursor is unchanged while the task is open: request identity is
        # stable when the task's prefix is re-executed from a checkpoint.
        url = self.config.url.format(n=self.state.cursor, step="a")
        if self.config.snapshot_mode == "wrong-task":
            # Deliberate side door, used only by the separate refusal witness.
            url += f"?host={secrets.token_hex(16)}"
        first = await ctx.fetch("GET", url)
        value = first.status + sum(first.body)
        if self.config.mode == "open-task":
            await ctx.sleep(1)
        second = await ctx.fetch(
            "GET", self.config.url.format(n=self.state.cursor, step="b")
        )
        value = value * 17 + second.status + sum(second.body)
        self.state.accumulator = (self.state.accumulator * 17 + value) % 65521
        self.state.task_counter += 1
        ctx.emit(self.outgoing, Value(value=self.state.accumulator))
        self.next(ctx)
