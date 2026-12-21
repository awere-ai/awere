"""A world that commits a round only when both agents have acted.

The barrier is plain data (`arrived`): whichever action arrives first waits for the
other, however long the agents think and in whatever order the hosts happen to run.
"""

from dataclasses import dataclass, field

import awere_sdk as sdk

from simultaneous.schemas import Action, Config, Observation


@dataclass
class WorldState:
    round: int = 0
    arrived: dict[str, str] = field(default_factory=dict)


class SimultaneousWorld(sdk.Component[Config, WorldState]):
    lookahead = "1/10"
    deterministic = True

    action_a = sdk.In(Action)
    action_b = sdk.In(Action)
    observation_a = sdk.Out(Observation)
    observation_b = sdk.Out(Observation)
    start = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> WorldState:
        ctx.set_timer(self.start, after=0)
        return WorldState()

    @start.handler
    def on_start(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.begin_round(ctx)

    def begin_round(self, ctx: sdk.Context) -> None:
        self.state.round += 1
        for port in (self.observation_a, self.observation_b):
            ctx.emit(port, Observation(round=self.state.round), after="1/10")

    @action_a.handler
    def on_action_a(self, ctx: sdk.Context, input: sdk.Input[Action]) -> None:
        self.arrive(ctx, "a", input.value.agent)

    @action_b.handler
    def on_action_b(self, ctx: sdk.Context, input: sdk.Input[Action]) -> None:
        self.arrive(ctx, "b", input.value.agent)

    def arrive(self, ctx: sdk.Context, side: str, agent: str) -> None:
        self.state.arrived[side] = agent
        if len(self.state.arrived) == 2:
            ctx.evidence(
                {
                    "round": self.state.round,
                    "acted": dict(sorted(self.state.arrived.items())),
                }
            )
            self.state.arrived = {}
            self.begin_round(ctx)
