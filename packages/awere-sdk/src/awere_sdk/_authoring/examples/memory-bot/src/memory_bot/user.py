"""Read one line of the script, wait for the reply, then read the next."""

from dataclasses import dataclass

import awere_sdk as sdk

from memory_bot.schemas import Config, Message


@dataclass
class State:
    lines: list[str]
    index: int


class User(sdk.Component[Config, State]):
    lookahead = "1/10"
    deterministic = True
    says = sdk.Out(Message)
    hears = sdk.In(Message)
    turn = sdk.Timer()
    script = sdk.Data(mount="script", mode="ro", bound=True, optional=True)

    def check_config(self, config: Config) -> None:
        if config.start > len(config.lines):
            raise sdk.Invalid("/start", "choose a line in the script")

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.turn, at=1)
        path = self.script.path / "lines.txt"
        if path.is_file():
            return State(path.read_text(encoding="utf-8").splitlines(), 0)
        return State(list(config.lines), config.start - 1)

    @turn.handler
    def ask(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.emit(
            self.says,
            Message(text=self.state.lines[self.state.index]),
            after="1/10",
        )

    @hears.handler
    def record(self, ctx: sdk.Context, event: sdk.Input[Message]) -> None:
        ctx.evidence(
            {"prompt": self.state.lines[self.state.index], "reply": event.value.text}
        )
        self.state.index += 1
        if self.state.index == len(self.state.lines):
            ctx.end("complete", after="1/10")
        else:
            ctx.set_timer(self.turn, after=1)
