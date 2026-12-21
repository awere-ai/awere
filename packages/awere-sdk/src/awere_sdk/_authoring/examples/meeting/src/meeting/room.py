"""Give everyone a turn until three consecutive speakers agree."""

from dataclasses import dataclass

import awere_sdk as sdk

from meeting.schemas import Limits, Remark, Turn

ORDER = ("ana", "ben", "chloe")


@dataclass
class State:
    count: int = 0
    day: str = ""
    agreed: int = 0


class Room(sdk.Component[Limits, State]):
    lookahead = "1/2"
    deterministic = True

    start = sdk.Timer()
    hear = sdk.In(Remark)
    floor = sdk.Out(Turn)

    def initialize(self, ctx: sdk.Context, config: Limits) -> State:
        ctx.set_timer(self.start, at=0)
        return State()

    @start.handler
    def begin(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.emit(
            self.floor,
            Turn(next_speaker=ORDER[0], remark=Remark(text="")),
            after="1/2",
        )

    @hear.handler
    def relay(self, ctx: sdk.Context, event: sdk.Input[Remark]) -> None:
        state, remark = self.state, event.value
        speaker = ORDER[state.count % len(ORDER)]
        ctx.evidence({"speaker": speaker, "text": remark.text})
        state.count += 1
        state.agreed = state.agreed + 1 if state.day == remark.day else 1
        state.day = remark.day
        agreed = bool(state.day) and state.agreed == len(ORDER)
        if agreed or state.count == self.config.messages:
            ctx.evidence(
                {"day": state.day if agreed else None, "messages": state.count}
            )
            next_speaker = ""
        else:
            next_speaker = ORDER[state.count % len(ORDER)]
        ctx.emit(
            self.floor, Turn(next_speaker=next_speaker, remark=remark), after="1/2"
        )
