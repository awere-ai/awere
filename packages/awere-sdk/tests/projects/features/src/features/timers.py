"""Keyed timers: one declaration, several instances by key."""

from dataclasses import dataclass, field

import awere_sdk as sdk
from features.schemas import Config, Count


@dataclass
class TimersState:
    fired: list[str] = field(default_factory=list)


class Timers(sdk.Component[Config, TimersState]):
    deterministic = True
    lookahead = "1/10"

    count = sdk.Out(Count)
    alarm = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> TimersState:
        for key, after in (("a", 1), ("b", 2), ("c", 3)):
            ctx.set_timer(self.alarm, after=after * config.period, key=key)
        ctx.cancel_timer(self.alarm, key="c")
        return TimersState()

    @alarm.handler
    def on_alarm(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.fired.append(str(event.key))
        ctx.emit(
            self.count,
            Count(n=len(self.state.fired), label=str(event.key)),
            after="1/10",
        )
