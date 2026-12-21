"""A replier that never answers: it only counts the questions."""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import ConfAnswerRoot as Answer
from fixture_schemas import ConfAskRoot as Ask
from fixture_schemas import ConfConfigRoot as Config


@dataclass
class SilentState:
    heard: int = 0


class Silent(sdk.Component[Config, SilentState]):
    lookahead = "1/10"
    deterministic = True

    ask = sdk.Serve(Ask, Answer, reply_port="answer")

    def initialize(self, ctx: sdk.Context, config: Config) -> SilentState:
        return SilentState()

    @ask.handler
    def on_ask(self, ctx: sdk.Context, input: sdk.Requested[Ask, Answer]) -> None:
        self.state.heard += 1
