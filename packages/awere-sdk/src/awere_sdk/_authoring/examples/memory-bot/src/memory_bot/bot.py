"""A text reply on each turn."""

from dataclasses import dataclass, field

import awere_sdk as sdk

from memory_bot.schemas import BotConfig, Message


@dataclass
class State:
    facts: dict[str, str] = field(default_factory=dict)


class Bot(sdk.Component[BotConfig, State]):
    deterministic = True
    hears = sdk.In(Message)
    says = sdk.Out(Message)

    def initialize(self, ctx: sdk.Context, config: BotConfig) -> State:
        return State()

    @hears.handler
    def respond(self, ctx: sdk.Context, event: sdk.Input[Message]) -> None:
        ctx.emit(self.says, Message(text=self.reply(event.value.text)))

    def reply(self, text: str) -> str:
        if text.startswith("My ") and " is " in text:
            key, value = text[3:].removesuffix(".").split(" is ", 1)
            self.state.facts[key] = value
            return "OK."
        if text.startswith("What is my "):
            key = text[11:].removesuffix("?")
            return self.state.facts.get(key, self.config.unknown)
        return self.config.unknown
