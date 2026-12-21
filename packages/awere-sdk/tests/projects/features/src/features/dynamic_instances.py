"""A world that changes its dynamic instances: it adds some of the group `agents` until an
add is refused at `max_instances`, then removes one. It fails the run when a reply is not
what the scenario's group (`max_instances` 2) gives, so a check passes only if the framework
answered `added`, `refused` and `removed`, each matched to its request by the tag."""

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
from features.schemas import Config


@dataclass
class CensusState:
    step: int = 0
    instances: list[str] = field(default_factory=list)
    answered: list[str] = field(default_factory=list)


class Census(sdk.Component[Config, CensusState]):
    lookahead = "1/10"
    deterministic = True

    pop = sdk.Request(DynamicInstance, DynamicInstance)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> CensusState:
        ctx.set_timer(self.tick, after=config.period)
        return CensusState()

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.step += 1
        step = self.state.step
        if step <= 3:
            ctx.request(
                self.pop,
                DynamicInstanceAdd(group="agents", name=f"a{step}"),
                tag=f"add-{step}",
                after="1/10",
            )
        else:
            ctx.request(
                self.pop,
                DynamicInstanceRemove(instance=self.state.instances[0]),
                tag="remove",
                after="1/10",
            )
        if step < 4:
            ctx.set_timer(self.tick, after=1)

    @pop.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
        tag, value = str(reply.request.tag), reply.value
        match tag, value:
            case "add-1" | "add-2", DynamicInstanceAdded():
                self.state.instances.append(value.instance)
            case "add-3", DynamicInstanceRefused(request="add", reason="max_instances"):
                pass
            case "remove", DynamicInstanceRemoved(instance=instance) if (
                instance == self.state.instances[0]
            ):
                pass
            case _:
                raise sdk.Fail(f"{tag} was answered with {value.encode()!r}")
        self.state.answered.append(tag)
