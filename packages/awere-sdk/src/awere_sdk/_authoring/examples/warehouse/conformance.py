"""How `awere-sdk check` exercises each component of the warehouse example alone.

The run as a whole is checked with the run-spec scenario `conformance.json`
(`awere component check conformance.json`).
"""

import awere_sdk as sdk
from warehouse.courier import WarehouseCourier
from warehouse.schemas import Action, CourierConfig, Observation, WorldConfig
from warehouse.world import WarehouseWorld

SCENARIO: sdk.JsonValue = {
    "width": 4,
    "height": 4,
    "maximum_tick": 4,
    "inbox_limit": 4,
    "blocked": [[1, 1]],
    "robots": [
        {"id": "robot-a", "position": [0, 0]},
        {"id": "robot-b", "position": [3, 3]},
    ],
    "packages": [
        {
            "id": "package-a",
            "owner": "robot-a",
            "appearance_tick": 1,
            "origin": [1, 0],
            "destination": [2, 0],
        },
    ],
}


def action(robot: str, kind: str, tick: int, **members: str) -> Action:
    return Action(
        robot_id=robot, kind=kind, issued_tick=tick, expires_tick=tick + 3, **members
    )


world = sdk.Scenario(
    WarehouseWorld,
    config=WorldConfig(scenario=SCENARIO),
    end=5,
    injections=[
        sdk.inject(
            WarehouseWorld.action_a,
            action("robot-a", "move", 1, direction="east"),
            at="3/2",
        ),
        sdk.inject(
            WarehouseWorld.action_b,
            action("robot-b", "radio", 1, recipient="robot-a", message="hello"),
            at="3/2",
        ),
        sdk.inject(WarehouseWorld.action_a, action("robot-a", "pickup", 2), at="5/2"),
    ],
    deterministic=True,
    run_ending=True,
)

courier = sdk.Scenario(
    WarehouseCourier,
    config=CourierConfig(),
    end=3,
    injections=[
        sdk.inject(
            WarehouseCourier.observation,
            Observation(
                robot_id="robot-a",
                tick=tick,
                position=position,
                local_sensor=[],
                tasks=[
                    {
                        "id": "package-a",
                        "appearance_tick": 1,
                        "origin": [1, 0],
                        "destination": [2, 0],
                        "status": "available",
                    }
                ],
                score=0,
                messages=[],
            ),
            at=tick,
        )
        for tick, position in ((1, [0, 0]), (2, [1, 0]))
    ],
    deterministic=True,
)
