"""How `awere-sdk check` exercises each component of the simultaneous example alone.

The run as a whole is checked with the run-spec scenario `conformance.json`
(`awere component check conformance.json`).
"""

import awere_sdk as sdk
from simultaneous.agent import SimultaneousAgent
from simultaneous.schemas import Action, Config, Observation
from simultaneous.world import SimultaneousWorld

world = sdk.Scenario(
    SimultaneousWorld,
    config=Config(),
    end=2,
    injections=[
        sdk.inject(SimultaneousWorld.action_a, Action(agent="fast", round=1), at="1/5"),
        sdk.inject(SimultaneousWorld.action_b, Action(agent="slow", round=1), at="3/5"),
        sdk.inject(SimultaneousWorld.action_b, Action(agent="slow", round=2), at=1),
        sdk.inject(SimultaneousWorld.action_a, Action(agent="fast", round=2), at="6/5"),
    ],
    deterministic=True,
)

agent = sdk.Scenario(
    SimultaneousAgent,
    config=Config(agent_id="fast", think="1/10"),
    end=2,
    injections=[
        sdk.inject(SimultaneousAgent.observation, Observation(round=1), at="1/10"),
        sdk.inject(SimultaneousAgent.observation, Observation(round=2), at=1),
    ],
    deterministic=True,
)
