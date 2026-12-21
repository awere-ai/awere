"""A member that asks its World at every tick: a request of `payload` characters every
`period`; it counts the replies."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import SoakConfigRoot as Config
from fixture_schemas import SoakMessageRoot as Message


@dataclass
class PopMemberState:
    period: str
    payload: int
    n: int = 0
    answered: int = 0


class PopMember(sdk.Component[Config, PopMemberState]):
    lookahead = "1/100"
    deterministic = True

    act = sdk.Request(Message, Message, reply_port="act_reply")
    step = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> PopMemberState:
        ctx.set_timer(self.step, after=config.period)
        return PopMemberState(period=config.period, payload=config.payload)

    def restore(
        self,
        ctx: sdk.Context,
        config: Config,
        state: PopMemberState,
        *,
        previous: Config,
    ) -> PopMemberState:
        return state

    @step.handler
    def on_step(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.n += 1
        data = "i" * self.state.payload
        ctx.request(self.act, Message(n=self.state.n, data=data), after="1/100")
        ctx.set_timer(self.step, after=self.state.period)

    @act.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[Message]) -> None:
        self.state.answered += 1
