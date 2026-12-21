"""The warehouse example's own schemas: the schema package `warehouse`.

`awere-sdk pack` exports them as `build/schemas/`. Each document names its root struct
`Root` (`name="Root"`), as the example's documents always have, so that the documents
and their digests stay the same. A cell is `[x, y]`; directions are north, east, south
and west.
"""

import awere_sdk as sdk


@sdk.schema(
    id="warehouse.observation",
    version="1.0",
    description="The private view of one robot at one tick.",
)
class Observation(sdk.Struct, name="Root"):
    robot_id: str
    tick: int
    position: list[int]
    # The four neighbouring cells: {"direction", "cell"}, the cell free, blocked,
    # robot or outside.
    local_sensor: list[sdk.JsonValue]
    # The robot's packages: {"id", "appearance_tick", "origin", "destination", "status"}.
    tasks: list[sdk.JsonValue]
    score: int
    # The radio messages delivered at this tick: {"delivery_tick", "sender",
    # "recipient", "message"}.
    messages: list[sdk.JsonValue]
    carrying: str | None = None
    held_action: str | None = None


@sdk.schema(
    id="warehouse.action",
    version="1.0",
    description="What a robot asks to do; the world holds it until it expires or is"
    " replaced.",
)
class Action(sdk.Struct, name="Root"):
    robot_id: str
    kind: str = sdk.field(doc="move, wait, pickup, drop or radio.")
    issued_tick: int
    expires_tick: int
    direction: str | None = None
    recipient: str | None = None
    message: str | None = None


# The world's configuration: the scenario (width, height, maximum_tick, inbox_limit,
# blocked cells, robots and packages) and the tick period (a duration, "n" or "n/d").
@sdk.schema(id="warehouse.world-config", version="1.0")
class WorldConfig(sdk.Struct, name="Root"):
    scenario: sdk.JsonValue = sdk.field(doc="The grid, the robots and the packages.")
    tick: str = "1"


# A courier's configuration: courier (carry its package) or wait, and how long it
# thinks (a duration, "n" or "n/d").
@sdk.schema(id="warehouse.courier-config", version="1.0")
class CourierConfig(sdk.Struct, name="Root"):
    mode: str = "courier"
    think: str = "1/4"
