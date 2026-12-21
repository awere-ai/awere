"""Finite causal script: state includes pending requests and deterministic counters."""

from dataclasses import dataclass, field

import awere_sdk as sdk
from awere_sdk.dynamic_instances import (
    DynamicInstance,
    DynamicInstanceAdd,
    DynamicInstanceAdded,
    DynamicInstanceRemove,
    DynamicInstanceRemoved,
)


class Action(sdk.Struct):
    at: int
    value: int


@sdk.schema(id="property.config", version="1.0")
class Config(sdk.Struct):
    actions: list[Action]
    seed: int = 0
    mode: str = "message"
    url: str = "http://plain.test/value"
    snapshot_mode: str = "complete"
    groups: list[str] = []
    group_size: int = 1


@sdk.schema(id="property.value", version="1.0")
class Value(sdk.Struct):
    value: int


@dataclass
class State:
    cursor: int = 0
    accumulator: int = 0
    pending: list[sdk.Requested[Value, Value]] = field(default_factory=list)
    request_counter: int = 0
    task_counter: int = 0
    member: str | None = None
    members: list[str] = field(default_factory=list)


class Script(sdk.Component[Config, State]):
    deterministic = True
    lookahead = 0
    network = (sdk.Need("plain.test", optional=True),)
    incoming = sdk.In(Value)
    outgoing = sdk.Out(Value)
    ask = sdk.Request(Value, Value, reply_port="answer")
    question = sdk.Serve(Value, Value, reply_port="reply")
    population = sdk.Request(DynamicInstance, DynamicInstance)
    tick = sdk.Timer()
    release = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        if config.actions:
            ctx.set_timer(self.tick, at=config.actions[0].at)
        return State()

    def restore(
        self, ctx: sdk.Context, config: Config, state: State, *, previous: Config
    ) -> State:
        if config.snapshot_mode == "lossy":
            state.accumulator = 0
        return state

    def next(self, ctx: sdk.Context) -> None:
        self.state.cursor += 1
        if self.state.cursor < len(self.config.actions):
            ctx.set_timer(self.tick, at=self.config.actions[self.state.cursor].at)

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        action = self.config.actions[self.state.cursor]
        self.state.accumulator = (
            self.state.accumulator * 17 + action.value + self.config.seed
        ) % 65521
        value = Value(value=self.state.accumulator)
        if self.config.mode == "request":
            pending = ctx.request(self.ask, value, tag=str(self.state.request_counter))
            ctx.wake_on_replies(pending)
            self.state.request_counter += 1
        elif self.config.mode == "untagged":
            # Synchronous requests are sequential and untagged. All affirmative
            # comparisons must supply a full recording, never a live fallback.
            url = self.config.url.format(n=self.state.cursor, step="a")
            answer = ctx.fetch("GET", url)
            second = ctx.fetch(
                "GET", self.config.url.format(n=self.state.cursor, step="b")
            )
            value = Value(
                value=(answer.status + sum(answer.body)) * 17
                + second.status
                + sum(second.body)
            )
        elif self.config.mode == "group":
            if not self.state.members:
                for group in self.config.groups or ["members"]:
                    for index in range(self.config.group_size):
                        ctx.request(
                            self.population,
                            DynamicInstanceAdd(
                                group=group,
                                name=f"m{index}",
                                config={"actions": [], "seed": self.config.seed},
                            ),
                        )
            else:
                for member in self.state.members:
                    ctx.request(
                        self.population,
                        DynamicInstanceRemove(instance=member, reason="done"),
                    )
        ctx.emit(self.outgoing, value)
        self.next(ctx)

    @incoming.handler
    def on_input(self, ctx: sdk.Context, item: sdk.Input[Value]) -> None:
        self.state.accumulator = (
            self.state.accumulator * 17 + item.value.value
        ) % 65521

    @question.handler
    def on_question(
        self, ctx: sdk.Context, request: sdk.Requested[Value, Value]
    ) -> None:
        self.state.pending.append(request)
        ctx.set_timer(self.release, after=2)

    @release.handler
    def on_release(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        for request in self.state.pending:
            ctx.reply(request, Value(value=request.value.value * 2))
        self.state.pending.clear()

    @ask.handler
    def on_answer(self, ctx: sdk.Context, reply: sdk.Reply[Value]) -> None:
        ctx.wake_on_any()
        self.state.accumulator = (
            self.state.accumulator * 17 + reply.value.value
        ) % 65521
        ctx.emit(self.outgoing, Value(value=self.state.accumulator))

    @population.handler
    def on_population(
        self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]
    ) -> None:
        if isinstance(reply.value, DynamicInstanceAdded):
            self.state.members.append(reply.value.instance)
            self.state.member = self.state.members[0]
        elif isinstance(reply.value, DynamicInstanceRemoved):
            self.state.members.remove(reply.value.instance)
            self.state.member = self.state.members[0] if self.state.members else None
