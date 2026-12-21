"""A world that asks for population members with `ctx.request`, the later request first
in number and the earlier one first in time, and records which tag each reply answers.

With a capacity of one the framework answers the request that is emitted first with
`added` and the other with `refused`, which is the order opposite to the numbers of the
requests: only the echoed `reference` (`awere.dynamic-instances` 1.1) tells them apart."""

from dataclasses import dataclass, field

import awere_sdk as sdk
from awere_sdk.dynamic_instances import DynamicInstance, DynamicInstanceAdd
from fixture_schemas import ExampleConfigRoot as Config
from fixture_schemas import TurnActRoot as Act
from fixture_schemas import TurnObsRoot as Obs


@dataclass
class RequesterState:
    turn: int = 0
    answers: list[str] = field(default_factory=list)


class Requester(sdk.Component[Config, RequesterState]):
    lookahead = "1/10"
    deterministic = True

    act = sdk.In(Act)
    obs = sdk.Out(Obs)
    pop = sdk.Request(DynamicInstance, DynamicInstance)
    tick = sdk.Timer()
    ask = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> RequesterState:
        ctx.set_timer(self.tick, after=1)
        ctx.set_timer(self.ask, after="1/2")
        return RequesterState()

    def restore(
        self,
        ctx: sdk.Context,
        config: Config,
        state: RequesterState,
        *,
        previous: Config,
    ) -> RequesterState:
        return state

    @ask.handler
    def on_ask(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        late = DynamicInstanceAdd(group="agents", name="late", config={"name": "m"})
        early = DynamicInstanceAdd(group="agents", name="early", config={"name": "m"})
        ctx.request(self.pop, late, tag="late", after=1)
        ctx.request(self.pop, early, tag="early")

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.turn += 1
        ctx.emit(self.obs, Obs(turn=self.state.turn, action=0), after="1/10")
        ctx.set_timer(self.tick, after=1)

    @pop.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
        answer = f"{reply.request.tag}:{type(reply.value).__name__}:{reply.request.id}"
        self.state.answers.append(answer)
        ctx.evidence({"answer": answer})

    @act.handler
    def on_act(self, ctx: sdk.Context, input: sdk.Input[Act]) -> None:
        pass
