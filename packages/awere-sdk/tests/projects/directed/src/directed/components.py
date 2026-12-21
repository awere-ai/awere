"""The hub, its dynamic instances and the log."""

from dataclasses import dataclass, field

import awere_sdk as sdk
from awere_sdk.dynamic_instances import (
    DynamicInstance,
    DynamicInstanceAdd,
    DynamicInstanceAdded,
)
from directed.schemas import Config, Note


@dataclass
class HubState:
    greeting: str = "hello"
    step: int = 0
    instances: list[str] = field(default_factory=list)


class Hub(sdk.Component[Config, HubState]):
    """Adds two dynamic instances, then observes each one on its own. Its first report is kept
    across the checkpoint as an `after=` step."""

    lookahead = "1/10"
    deterministic = True

    pop = sdk.Request(DynamicInstance, DynamicInstance)
    observation = sdk.Out(Note)
    report = sdk.Out(Note)
    action = sdk.In(Note)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> HubState:
        ctx.set_timer(self.tick, after=1)
        return HubState(greeting=config.greeting)

    def restore(
        self, ctx: sdk.Context, config: Config, state: HubState, *, previous: Config
    ) -> HubState:
        state.greeting = config.greeting
        return state

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.step += 1
        step = self.state.step
        if step == 1:
            for name in ("a", "b"):
                ctx.request(
                    self.pop,
                    DynamicInstanceAdd(group="agents", name=name, config={}),
                    after="1/10",
                )
        for instance in self.state.instances:
            ctx.emit(
                self.observation,
                Note(text=f"{self.state.greeting} {instance} {step}"),
                to=instance,
                after="1/10",
            )
        if step == 2:
            ctx.emit(self.report, Note(text="kept"), to="log", after="3/2")
        if step < 5:
            ctx.set_timer(self.tick, after=1)

    @pop.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
        if not isinstance(reply.value, DynamicInstanceAdded):
            raise sdk.Fail(f"the add was answered with {reply.value.encode()!r}")
        self.state.instances.append(reply.value.instance)

    @action.handler
    def on_action(self, ctx: sdk.Context, input: sdk.Input[Note]) -> None:
        ctx.emit(self.report, Note(text=f"from {input.sender}"), to="log", after="1/10")


class Agent(sdk.Component[Config, None]):
    """Answers the sender of each observation, and nobody else on the port."""

    lookahead = "1/10"
    deterministic = True

    observation = sdk.In(Note)
    action = sdk.Out(Note)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @observation.handler
    def on_observation(self, ctx: sdk.Context, input: sdk.Input[Note]) -> None:
        # An injection comes from `awere`, which no output can name.
        sender = None if input.sender == "awere" else input.sender
        ctx.emit(self.action, Note(text=input.value.text), to=sender, after="1/10")


class Log(sdk.Component[Config, None]):
    """Takes notes. As `tap` it shows what a tap sees: only what is addressed to it."""

    deterministic = True

    note = sdk.In(Note)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @note.handler
    def on_note(self, ctx: sdk.Context, input: sdk.Input[Note]) -> None:
        return None
