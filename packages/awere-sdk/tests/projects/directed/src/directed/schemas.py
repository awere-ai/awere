"""The schemas of the directed fixture."""

import awere_sdk as sdk


@sdk.schema(id="sdktest.directed.config", version="1.0")
class Config(sdk.Struct):
    greeting: str = "hello"


@sdk.schema(id="sdktest.directed.note", version="1.0")
class Note(sdk.Struct):
    text: str
