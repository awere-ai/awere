"""The fixture project's own schemas."""

from typing import Annotated

import awere_sdk as sdk


@sdk.schema(id="sdktest.features.config", version="1.0")
class Config(sdk.Struct):
    """Every fixture's configuration."""

    period: Annotated[int, sdk.Min(1)] = 1


@sdk.schema(id="sdktest.features.count", version="1.0")
class Count(sdk.Struct):
    n: int
    label: str = ""


@sdk.schema(id="sdktest.features.question", version="1.0")
class Question(sdk.Struct):
    q: int


@sdk.schema(id="sdktest.features.answer", version="1.0")
class Answer(sdk.Struct):
    a: int


@sdk.schema(id="sdktest.features.picture", version="1.0")
class Picture(sdk.Struct):
    caption: str
    image: Annotated[sdk.Object, sdk.MediaTypes("image/png")]


Blob = sdk.alias(
    "sdktest.features.blob",
    "1.0",
    Annotated[sdk.Object, sdk.MediaTypes("application/octet-stream")],
)


@sdk.schema(id="sdktest.features.move", version="1.0")
class Move(sdk.Struct):
    source: str
    target: str
    note: str | None = None
