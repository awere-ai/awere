"""Schemas for the timer-driven example.

`awere-sdk pack` exports them as `build/schemas/`. Each document names its root struct
`Root` (`name="Root"`), as the example's documents always have, so that the documents
and their digests stay the same.
"""

import awere_sdk as sdk


# A tick of the world's timer, as the world emits it.
@sdk.schema(id="timer-driven.tick", version="1.0")
class Tick(sdk.Struct, name="Root"):
    tick: int


# A tick as the converter passes it on.
@sdk.schema(id="timer-driven.message", version="1.0")
class Message(sdk.Struct, name="Root"):
    converted: bool
    tick: int


# The agent's report of a complete batch: its ticks, and how many batches so far.
@sdk.schema(id="timer-driven.report", version="1.0")
class Report(sdk.Struct, name="Root"):
    batch: list[int]
    batches: int


# The configuration of every component: the agent's batch size and the world's period
# (a duration in seconds, "n" or "n/d"); the converter uses none of it.
@sdk.schema(id="timer-driven.config", version="1.0")
class Config(sdk.Struct, name="Root"):
    batch: int = 2
    period: str = "1"
