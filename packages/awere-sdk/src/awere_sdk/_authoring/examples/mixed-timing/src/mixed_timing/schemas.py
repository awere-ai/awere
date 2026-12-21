"""Schemas for the mixed-timing example.

`awere-sdk pack` exports them as `build/schemas/`. Each document names its root struct
`Root` (`name="Root"`), as the example's documents always have, so that the documents
and their digests stay the same.
"""

import awere_sdk as sdk


# A tick of the world's slow timer.
@sdk.schema(id="mixed-timing.tick", version="1.0")
class Tick(sdk.Struct, name="Root"):
    tick: int


# A tick as the converter passes it on, a second later.
@sdk.schema(id="mixed-timing.message", version="1.0")
class Message(sdk.Struct, name="Root"):
    converted: bool
    tick: int


# The configuration of every component: the world's period (a duration in seconds, "n"
# or "n/d"); the others use none of it.
@sdk.schema(id="mixed-timing.config", version="1.0")
class Config(sdk.Struct, name="Root"):
    period: str = "10"
