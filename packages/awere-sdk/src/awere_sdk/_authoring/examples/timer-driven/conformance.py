"""How `awere-sdk check` exercises each component of the timer-driven example alone.

The run as a whole is checked with the run-spec scenario `conformance.json`
(`awere component check conformance.json`).
"""

import awere_sdk as sdk
from timer_driven.agent import TimerDrivenBatchAgent
from timer_driven.converter import TimerDrivenConverter
from timer_driven.schemas import Config, Message, Tick
from timer_driven.world import TimerDrivenWorld

world = sdk.Scenario(
    TimerDrivenWorld, config=Config(period="1"), end=4, deterministic=True
)

converter = sdk.Scenario(
    TimerDrivenConverter,
    config=Config(),
    end=3,
    injections=[
        sdk.inject(TimerDrivenConverter.raw, Tick(tick=1), at=1),
        sdk.inject(TimerDrivenConverter.raw, Tick(tick=2), at=2),
    ],
    deterministic=True,
)

agent = sdk.Scenario(
    TimerDrivenBatchAgent,
    config=Config(batch=2),
    end=4,
    injections=[
        sdk.inject(TimerDrivenBatchAgent.message, Message(converted=True, tick=n), at=n)
        for n in (1, 2, 3)
    ],
    deterministic=True,
)
