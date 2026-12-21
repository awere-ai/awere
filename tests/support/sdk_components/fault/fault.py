"""Fails on its first timer and leaks its credential into the message and onto stderr."""

import json
import sys
from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ExampleConfigRoot as Config
from fixture_schemas import TurnObsRoot as Obs


@dataclass
class FaultState:
    token: str


class C(sdk.Component[Config, FaultState]):
    deterministic = True

    inbound = sdk.In(Obs, name="in")
    out = sdk.Out(Obs)
    boom = sdk.Timer()
    token = sdk.Credential(use="insecure_plaintext", scope="external-resource")

    def initialize(self, ctx: sdk.Context, config: Config) -> FaultState:
        state = FaultState(token=ctx.insecure_credential(self.token))
        ctx.set_timer(self.boom, after=1)
        return state

    def restore(
        self, ctx: sdk.Context, config: Config, state: FaultState, *, previous: Config
    ) -> FaultState:
        return state

    @boom.handler
    def on_boom(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        print(f"about to fail with {self.state.token}", file=sys.stderr)
        token = self.state.token
        message = (
            f"cannot log in with {token} {token!r} {token!a} "
            f"{json.dumps(token)} {json.dumps(token, ensure_ascii=False)}"
        )
        print(message, file=sys.stderr)
        raise RuntimeError(message)

    @inbound.handler
    def never(self, ctx: sdk.Context, input: sdk.Input[Obs]) -> None:
        pass
