"""A dynamic instance: answers every observation with an action.

Its agent name shows its instance name (`<group>-N`) and the launch
settings of its group: an environment variable and the length of a granted
credential (never the credential itself).
"""

import os
from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ExampleConfigRoot as Config
from fixture_schemas import TurnActRoot as Act
from fixture_schemas import TurnObsRoot as Obs


@dataclass
class MemberState:
    name: str


class Member(sdk.Component[Config, MemberState]):
    lookahead = "1/10"
    deterministic = True

    obs = sdk.In(Obs)
    act = sdk.Out(Act)
    token = sdk.Credential(use="insecure_plaintext", scope="external-resource")

    def initialize(self, ctx: sdk.Context, config: Config) -> MemberState:
        mode = os.environ.get("MEMBER_MODE", "-")
        if mode == "held":
            ctx.wake_on_timers()
        credential = len(ctx.insecure_credential(self.token))
        return MemberState(name=f"{ctx.instance}/{config.name}:{mode}:{credential}")

    def restore(
        self, ctx: sdk.Context, config: Config, state: MemberState, *, previous: Config
    ) -> MemberState:
        if os.environ.get("MEMBER_MODE") == "held":
            ctx.wake_on_timers()
        return state

    @obs.handler
    def observe(self, ctx: sdk.Context, input: sdk.Input[Obs]) -> None:
        turn = input.value.turn
        ctx.emit(
            self.act,
            Act(agent=self.state.name, action=turn, observed=turn),
            after="1/10",
        )
