"""Settings for the chat-completions request."""

from typing import Annotated

import awere_sdk as sdk


@sdk.schema(version="1.0")
class Config(sdk.Struct):
    model: Annotated[str, sdk.MinLength(1)]
    path: str = "/v1/chat/completions"
    system: str = "Remember facts. Reply briefly."
