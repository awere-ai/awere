"""The world of the turn-based example, with a view format: it shows its turn.

Every observation it emits is also a view of the format `example.world`: the turn
and the last action. Every third view is a `sync` view (a whole frame); the others
are patches. `config.name` is the instance's label and is carried in each view.
"""

import time
from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ExampleConfigRoot as Config
from fixture_schemas import TurnActRoot as Act
from fixture_schemas import TurnObsRoot as Obs

FORMAT = "example.world"
EVERY = 3


@dataclass
class WorldState:
    turn: int = 0
    slow: bool = False


class World(sdk.Component[Config, WorldState]):
    lookahead = "1/10"
    deterministic = True
    views = (sdk.View(FORMAT, version=1),)

    action = sdk.In(Act)
    observation = sdk.Out(Obs)
    start = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> WorldState:
        ctx.set_timer(self.start, after=0)
        return WorldState(slow=config.name == "slow")

    @start.handler
    def on_start(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.view({"turn": 0, "action": 0, "frame": True}, format=FORMAT)
        ctx.emit(self.observation, Obs(turn=0, action=0), after="1/10")

    @action.handler
    def act(self, ctx: sdk.Context, input: sdk.Input[Act]) -> None:
        self.state.turn += 1
        turn = self.state.turn
        if self.state.slow:
            time.sleep(0.05)  # a run that a viewer can watch while it runs
        whole = turn % EVERY == 0
        ctx.view(
            {"turn": turn, "action": input.value.action, "frame": whole},
            format=FORMAT,
            sync=whole,
        )
        ctx.emit(
            self.observation,
            Obs(turn=turn, action=input.value.action),
            after="1/10",
        )
