"""Schemas for the turn-based example.

`awere-sdk pack` exports them as `build/schemas/`. Each document names its root struct
`Root` (`name="Root"`), as the example's documents always have, so that the documents
and their digests stay the same.
"""

import awere_sdk as sdk


@sdk.schema(
    id="turn-based.observation",
    version="1.0",
    description="What the world tells the agent: the turn, and the number of the agent's"
    " last action.",
)
class Observation(sdk.Struct, name="Root"):
    turn: int
    action: int


@sdk.schema(
    id="turn-based.action",
    version="1.0",
    description="What the agent does: its name, its action number and the turn it saw.",
)
class Action(sdk.Struct, name="Root"):
    agent: str
    action: int
    observed: int


# The configuration of both components; the world uses none of it.
@sdk.schema(id="turn-based.config", version="1.0")
class Config(sdk.Struct, name="Root"):
    agent_id: str = "agent"
