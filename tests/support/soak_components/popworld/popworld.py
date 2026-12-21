"""A run-ending World with dynamic instances: it adds `state_items` instances of the group
`agents`, `blob_every` at each tick (all at its first tick when that is 0), each asking
with `state_bytes` characters at every `period`; it serves their `act` requests with a
reply of `payload` characters, records evidence at every tick when `evidence` is set
and ends the run at tick `end_at`. With `state_items` 0 the instances are static
instances wired in the run spec."""

from dataclasses import dataclass

import awere_sdk as sdk
from awere_sdk.dynamic_instances import DynamicInstance, DynamicInstanceAdd
from fixture_schemas import SoakConfigRoot as Config
from fixture_schemas import SoakMessageRoot as Message


@dataclass
class PopWorldState:
    period: str
    end_at: int
    members: int
    per_tick: int
    payload: int
    asking: int
    evidence: bool
    n: int = 0
    added: int = 0
    served: int = 0


class PopWorld(sdk.Component[Config, PopWorldState]):
    lookahead = "1/100"
    deterministic = True

    act = sdk.Serve(Message, Message, reply_port="act_reply")
    pop = sdk.Request(DynamicInstance, DynamicInstance)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> PopWorldState:
        ctx.set_timer(self.tick, after=0)
        return PopWorldState(
            period=config.period,
            end_at=config.end_at,
            members=config.state_items,
            per_tick=config.blob_every if config.blob_every > 0 else config.state_items,
            payload=config.payload,
            asking=config.state_bytes,
            evidence=config.evidence,
        )

    def restore(
        self,
        ctx: sdk.Context,
        config: Config,
        state: PopWorldState,
        *,
        previous: Config,
    ) -> PopWorldState:
        return state

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        state = self.state
        state.n += 1
        while state.added < state.members and state.added < state.n * state.per_tick:
            state.added += 1
            ctx.request(
                self.pop,
                DynamicInstanceAdd(
                    group="agents",
                    name=f"a{state.added}",
                    config={"period": state.period, "payload": state.asking},
                ),
                tag=f"add-{state.added}",
            )
        if state.evidence:
            ctx.evidence({"tick": state.n, "served": state.served})
        if state.end_at and state.n >= state.end_at:
            ctx.end("done", f"tick {state.n}")
        else:
            ctx.set_timer(self.tick, after=state.period)

    @pop.handler
    def on_pop(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
        pass

    @act.handler
    def on_act(
        self, ctx: sdk.Context, request: sdk.Requested[Message, Message]
    ) -> None:
        self.state.served += 1
        data = "o" * self.state.payload
        ctx.reply(request, Message(n=request.value.n, data=data), after="1/100")
