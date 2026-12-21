"""The scenarios of the directed fixture: the hub names `log` and its dynamic instances."""

from directed.components import Agent, Hub, Log
from directed.schemas import Config, Note

import awere_sdk as sdk

scenarios = [
    sdk.Scenario(
        Hub,
        config=Config(),
        end=7,
        receivers=("log",),
        dynamic_group="agents",
        max_instances=4,
        deterministic=True,
    ),
    sdk.Scenario(
        Agent,
        config=Config(),
        end=3,
        injections=[sdk.inject(Agent.observation, Note(text="x"), at=1)],
        deterministic=True,
    ),
    sdk.Scenario(Log, config=Config(), end=3, deterministic=True),
]
