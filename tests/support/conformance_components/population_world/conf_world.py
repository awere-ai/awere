"""A conforming world that changes its dynamic instances: it adds dynamic instances of the group
`member` until one add is refused at `max_instances`, removes one, and removes an unknown
dynamic instance. Every request carries a tag, and the reply is matched to its request by the tag
of the `sdk.Pending` it answers."""

from dataclasses import dataclass, field

import awere_sdk as sdk
from awere_sdk.dynamic_instances import (
    DynamicInstance,
    DynamicInstanceAdd,
    DynamicInstanceAdded,
    DynamicInstanceRefused,
    DynamicInstanceRemove,
    DynamicInstanceRemoved,
)
from fixture_schemas import ConfConfigRoot as Config


@dataclass
class WorldState:
    step: int = 0
    instances: list[str] = field(default_factory=list)
    outcomes: dict[str, str] = field(default_factory=dict)
    """The outcome of each request, by the tag of its `sdk.Pending`."""


class PopulationWorld(sdk.Component[Config, WorldState]):
    lookahead = "1/10"
    deterministic = True

    pop = sdk.Request(DynamicInstance, DynamicInstance)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> WorldState:
        ctx.set_timer(self.tick, after=1)
        return WorldState()

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.step += 1
        step = self.state.step
        if step <= 4:
            ctx.request(
                self.pop,
                DynamicInstanceAdd(group="member", name=f"m{step}"),
                tag=f"add-{step}",
                after="1/10",
            )
        elif step == 5:
            first = self.state.instances[0] if self.state.instances else "none-1"
            ctx.request(
                self.pop,
                DynamicInstanceRemove(instance=first, reason="done"),
                tag="remove-first",
                after="1/10",
            )
        elif step == 6:
            ctx.request(
                self.pop,
                DynamicInstanceRemove(instance="member-99"),
                tag="remove-unknown",
                after="1/10",
            )
        if step < 6:
            ctx.set_timer(self.tick, after=1)

    @pop.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
        tag = str(reply.request.tag)
        value = reply.value
        match value:
            case DynamicInstanceAdded():
                self.state.instances.append(value.instance)
                outcome = f"added {value.instance} {value.name}"
            case DynamicInstanceRemoved():
                outcome = f"removed {value.instance}"
            case DynamicInstanceRefused():
                outcome = f"refused {value.request} {value.reason}"
            case _:
                raise sdk.Fail("a request was answered with a request")
        self.state.outcomes[tag] = outcome
        ctx.evidence({"tag": tag, "outcome": outcome})
