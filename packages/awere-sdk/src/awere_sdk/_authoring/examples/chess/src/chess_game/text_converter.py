"""A converter between the chess world and a text policy (S3 3.7).

It renders an observation as a text request and parses a text response into an action.
"""

import awere_sdk as sdk

from chess_game.schemas import (
    Action,
    ConverterConfig,
    Observation,
    TextRequest,
    TextResponse,
)


class TextConverter(sdk.Component[ConverterConfig, None]):
    lookahead = "1/10"
    deterministic = True

    observation = sdk.In(Observation)
    response = sdk.In(TextResponse)
    request = sdk.Out(TextRequest)
    action = sdk.Out(Action)

    def initialize(self, ctx: sdk.Context, config: ConverterConfig) -> None:
        return None

    @observation.handler
    def render(self, ctx: sdk.Context, item: sdk.Input[Observation]) -> None:
        observation = item.value
        ctx.emit(
            self.request,
            TextRequest(
                text=f"Position {observation.position}; choose one "
                "candidate exactly as written.",
                choices=observation.legal_moves,
            ),
            after="1/10",
        )

    @response.handler
    def parse(self, ctx: sdk.Context, item: sdk.Input[TextResponse]) -> None:
        response = item.value
        if response.text not in response.choices:
            raise ValueError("the text response is not one of the offered moves")
        ctx.emit(self.action, Action(move=response.text), after="1/10")
