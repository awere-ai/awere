"""How `awere-sdk check` exercises each component of the turn-based example alone.

The run as a whole is checked with the run-spec scenario `conformance.json`
(`awere component check conformance.json`).
"""

import awere_sdk as sdk
from turn_based.agent import TurnBasedAgent
from turn_based.schemas import Action, Config, Observation
from turn_based.task_agent import TurnBasedTaskAgent
from turn_based.world import TurnBasedWorld

world = sdk.Scenario(
    TurnBasedWorld,
    config=Config(),
    end=2,
    injections=[
        sdk.inject(
            TurnBasedWorld.action, Action(agent="ada", action=1, observed=0), at="1/2"
        ),
        sdk.inject(
            TurnBasedWorld.action, Action(agent="ada", action=2, observed=1), at=1
        ),
    ],
    deterministic=True,
)

agent = sdk.Scenario(
    TurnBasedAgent,
    config=Config(agent_id="ada"),
    end=2,
    injections=[
        sdk.inject(
            TurnBasedAgent.observation, Observation(turn=0, action=0), at="1/10"
        ),
        sdk.inject(TurnBasedAgent.observation, Observation(turn=1, action=1), at=1),
    ],
    deterministic=True,
)

task_agent = sdk.Scenario(
    TurnBasedTaskAgent,
    config=Config(agent_id="ada"),
    end=2,
    injections=[
        sdk.inject(
            TurnBasedTaskAgent.observation, Observation(turn=0, action=0), at="1/10"
        ),
        sdk.inject(TurnBasedTaskAgent.observation, Observation(turn=1, action=1), at=1),
    ],
    deterministic=True,
)
