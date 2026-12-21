"""A generic text policy: it picks one of the choices it is offered. No chess in it."""

from dataclasses import dataclass

import awere_sdk as sdk

from chess_game.schemas import TextConfig, TextRequest, TextResponse


@dataclass
class TextState:
    selection: str
    think: str


class TextAgent(sdk.Component[TextConfig, TextState]):
    lookahead = "1/10"
    deterministic = True
    retry = "none"

    request = sdk.In(TextRequest)
    response = sdk.Out(TextResponse)

    def initialize(self, ctx: sdk.Context, config: TextConfig) -> TextState:
        return TextState(selection=config.selection, think=config.think)

    @request.handler
    def on_request(self, ctx: sdk.Context, input: sdk.Input[TextRequest]) -> None:
        choices = input.value.choices
        selected = choices[0] if self.state.selection == "first" else choices[-1]
        ctx.emit(
            self.response,
            TextResponse(text=selected, choices=choices),
            after=self.state.think,
        )
