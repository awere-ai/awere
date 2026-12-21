"""Schemas for the simultaneous example.

`awere-sdk pack` exports them as `build/schemas/`. Each document names its root struct
`Root` (`name="Root"`), as the example's documents always have, so that the documents
and their digests stay the same.
"""

import awere_sdk as sdk


# What the world tells each agent: the round to act in.
@sdk.schema(id="simultaneous.observation", version="1.0")
class Observation(sdk.Struct, name="Root"):
    round: int


# What an agent does: it acted in a round.
@sdk.schema(id="simultaneous.action", version="1.0")
class Action(sdk.Struct, name="Root"):
    agent: str
    round: int


# The configuration of both components: the agent's name and how long it thinks (a
# duration in seconds, "n" or "n/d"); the world uses none of it.
@sdk.schema(id="simultaneous.config", version="1.0")
class Config(sdk.Struct, name="Root"):
    agent_id: str = "agent"
    think: str = "1/4"
