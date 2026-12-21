"""A world that adds a dynamic instance at 1 s, removes it at 3 s and observes it."""

import json
from dataclasses import dataclass

import awere_sdk as sdk
from awere_sdk.dynamic_instances import (
    DynamicInstance,
    DynamicInstanceAdd,
    DynamicInstanceAdded,
    DynamicInstanceRemove,
)
from fixture_schemas import ExampleConfigRoot as Config
from fixture_schemas import TurnActRoot as Act
from fixture_schemas import TurnObsRoot as Obs


@dataclass
class SpawnerState:
    turn: int = 0
    instance: str | None = None
    acts: int = 0


class Spawner(sdk.Component[Config, SpawnerState]):
    lookahead = "1/10"
    deterministic = True

    act = sdk.In(Act)
    pop_reply = sdk.In(DynamicInstance)
    obs = sdk.Out(Obs)
    pop = sdk.Out(DynamicInstance)
    tick = sdk.Timer()
    add = sdk.Timer()
    remove = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> SpawnerState:
        ctx.set_timer(self.tick, after=1)
        ctx.set_timer(self.add, after="1/2")
        ctx.set_timer(self.remove, after=3)
        return SpawnerState()

    def restore(
        self,
        ctx: sdk.Context,
        config: Config,
        state: SpawnerState,
        *,
        previous: Config,
    ) -> SpawnerState:
        return state

    @add.handler
    def on_add(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.emit(
            self.pop,
            DynamicInstanceAdd(group="agents", name="a", config={"name": "m"}),
        )

    @remove.handler
    def on_remove(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        if self.state.instance is not None:
            ctx.emit(
                self.pop,
                DynamicInstanceRemove(instance=self.state.instance, reason="done"),
            )

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.turn += 1
        ctx.emit(
            self.obs, Obs(turn=self.state.turn, action=self.state.acts), after="1/10"
        )
        ctx.set_timer(self.tick, after=1)

    @pop_reply.handler
    def on_pop_reply(self, ctx: sdk.Context, input: sdk.Input[DynamicInstance]) -> None:
        ctx.evidence({"population": json.loads(input.value.encode())})
        if isinstance(input.value, DynamicInstanceAdded):
            self.state.instance = input.value.instance

    @act.handler
    def on_act(self, ctx: sdk.Context, input: sdk.Input[Act]) -> None:
        self.state.acts += 1
