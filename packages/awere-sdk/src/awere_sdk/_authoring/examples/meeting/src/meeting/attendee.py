"""Listen to everyone, then answer when given the floor."""

from dataclasses import dataclass, field

import awere_sdk as sdk

from meeting.schemas import Remark, Schedule, Turn

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")


@dataclass
class State:
    recent: list[str] = field(default_factory=list)


class Attendee(sdk.Component[Schedule, State]):
    lookahead = "1/2"
    deterministic = True

    listen = sdk.In(Turn)
    speak = sdk.Out(Remark)

    def initialize(self, ctx: sdk.Context, config: Schedule) -> State:
        return State()

    def restore(
        self, ctx: sdk.Context, config: Schedule, state: State, *, previous: Schedule
    ) -> State:
        state.recent = state.recent[-config.memory :]
        return state

    @listen.handler
    def hear(self, ctx: sdk.Context, event: sdk.Input[Turn]) -> None:
        turn = event.value
        if turn.remark.text:
            # Even an acceptance takes up one place in memory.
            self.state.recent.append(turn.remark.ruled_out)
            self.state.recent = self.state.recent[-self.config.memory :]
        if turn.next_speaker == self.config.name:
            ctx.emit(self.speak, self.reply(turn.remark.day), after="1/2")

    def reply(self, day: str) -> Remark:
        if day and day not in self.config.busy:
            return Remark(text=f"{day} works for me.", day=day)
        reason = f"I can't do {day}. " if day else ""
        for option in DAYS:
            if option not in self.config.busy and option not in self.state.recent:
                return Remark(
                    text=f"{reason}How about {option}?", day=option, ruled_out=day
                )
        return Remark(text=reason + "I'm out of ideas.", ruled_out=day)
